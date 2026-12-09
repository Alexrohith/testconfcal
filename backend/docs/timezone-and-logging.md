# UTC Timezone and Logging Policy

## Canonical timezone

UTC is the canonical business timezone for ConfCal digest calculations. Daily
deadline digests use the UTC calendar date for the 7-, 3-, and 1-day milestones.
The daily worker captures one timezone-aware UTC instant and uses it for both
the date selection and delivery timestamps. No per-user timezone is applied.

The weekly digest uses the latest correlated successful IEEE sync's
`finished_at` as the exclusive end of its reporting period and examines the
preceding seven days as `[start_utc, end_utc)`. Sync timestamps are
timezone-aware in PostgreSQL and are normalized to UTC before calculating the
period. Conference inclusion is based on `created_at`; a later `updated_at`
does not make an older conference new.

## Conference timestamp writers and historical data

`conferences.created_at` is currently a PostgreSQL `TIMESTAMP WITHOUT TIME
ZONE` column. The IEEE importer in `scripts/import_conferences.py` omits
`created_at` for new rows, so PostgreSQL supplies its default. The baseline
schema and migration 009 make that default explicitly UTC for new rows. The
shared SQLAlchemy PostgreSQL engine also initializes sessions with
`timezone=UTC`. The importer explicitly assigns UTC to `updated_at` on
PostgreSQL upserts. SQLite remains a test-only compatibility path and its
`CURRENT_TIMESTAMP` values are UTC.

No application API route writes conference timestamps; the IEEE importer is
the repository-managed conference writer. Other direct database writers must
use UTC as well.

A naive historical timestamp does not contain enough information to determine
the timezone in which it was originally written. The weekly worker treats
legacy values as UTC, but rows written while a non-UTC PostgreSQL session was
active may be assigned to the wrong reporting period. Migration 009 changes
only defaults for future writes and does not update or reinterpret existing
rows. PostgreSQL behavior and the historical data distribution have not been
verified against production.

If a later migration converts this column to `TIMESTAMPTZ`, first inventory
all writers and session-timezone history. Convert only rows whose source
timezone is established; isolate unknown rows for review rather than silently
assigning them UTC. Validate period-boundary results in staging before
deploying. No historical conversion is part of this phase.

## Retry encryption key operations

`EMAIL_RETRY_ENCRYPTION_KEY` must be a valid Fernet key and must remain
available while encrypted retry payloads are pending. Missing or invalid keys
fail closed before a new delivery is claimed; decryption failures are reported
using a non-sensitive error category and do not expose payloads or key
material.

Do not rotate the production key while pending payloads may exist. The service
supports a primary Fernet key and an optional comma-separated
`EMAIL_RETRY_ENCRYPTION_PREVIOUS_KEYS` key ring. During rotation, configure the
new key as the primary and retain every old key in the previous-key secret;
new payloads use the primary while pending payloads remain decryptable using
the previous keys. Keep the old keys configured until their pending payloads
have been retried or otherwise safely retired, then remove them. Never log
keys, plaintext payloads, or token-bearing URLs.

## Digest preference defaults

The `users_seed_email_preferences` trigger inserts only a new user's `user_id`
into `user_email_preferences`; the column defaults determine the initial
preferences. Migration 010 sets both digest defaults to `TRUE` using
`ALTER COLUMN ... SET DEFAULT`. It does not update existing preference rows,
so existing opt-outs remain unchanged.

The approved staging database was observed with both defaults set to `FALSE`.
The prepared, idempotent staging correction is:

```sql
BEGIN;

ALTER TABLE public.user_email_preferences
    ALTER COLUMN daily_deadline_digest_enabled SET DEFAULT TRUE,
    ALTER COLUMN weekly_new_conference_digest_enabled SET DEFAULT TRUE;

COMMIT;
```

This correction has not been executed. After explicit approval, apply it only
to the approved staging database, then verify both `information_schema`
`column_default` values and run the new-user/opt-out regression test. Do not
bulk-update existing preference rows.

## Gmail SMTP quota

Google's personal Gmail limit is up to 500 messages per rolling 24 hours and
up to 100 recipients per SMTP message. Google does not publish a fixed monthly
sending quota. ConfCal applies a more conservative application limit: at most
100 messages in any rolling 24-hour window, with no more than 80 digest
messages and 20 essential/transactional messages in that same window. These
category limits share the 100-message total; the 20 essential slots cannot be
consumed by digests. ConfCal currently sends one recipient per SMTP message.
The rolling counter tracks ConfCal reservations; other senders using the same
Gmail account also consume Google's 500-message provider limit and must be
accounted for separately.

Gmail reservations are stored separately from Resend quota records. A
singleton database lock serializes reservation checks so concurrent workers
cannot exceed the shared rolling-window budget. Reservations expire exactly
24 hours after creation; quota deferrals are scheduled for the earliest
reservation expiry that can free the blocked capacity. Successful or uncertain
SMTP submissions remain counted. Retries reuse their original reservation,
including after a worker crash, so an uncertain submission is not charged a
second time. A known rejection releases a new reservation.

There is no Gmail monthly counter or monthly quota assumption in the Gmail
SMTP path.

## Resend quota (provider-specific)

The Resend free-tier hard limits are 100 emails per UTC day and 3,000 per UTC
month. ConfCal limits non-critical daily and weekly digests to 85 per UTC day,
leaving 15 daily slots for essential transactional messages. Essential sends
may use those reserved slots, but all Resend sends still count against the
100-per-day and 3,000-per-month limits. Digest traffic never falls back to
Gmail SMTP when a Resend quota is full.

Quota usage is reserved atomically in PostgreSQL before a Resend request. The
database records daily and monthly usage and a unique reservation for each
delivery attempt. Accepted and uncertain requests remain counted; explicit
provider rejections release the reservation. This deliberately favors staying
under provider limits if delivery outcome is uncertain.

When a quota is exhausted, the existing delivery-ledger row is deferred until
the next UTC day or month boundary. Its retry payload is retained, no provider
request is made, and this deferral does not consume a delivery retry attempt.
The retry worker processes the due ledger row using its retained encrypted
payload, including when a first-attempt quota deferral reset the attempt count
to zero. It clears the payload only after a successful delivery or an explicit
terminal decision. Existing preferences, unsubscribe checks, delivery keys,
and Resend idempotency remain in force. `send_rendered_email` uses essential
priority by default; digest entry points use digest priority.

The retry GitHub Actions workflow runs every 10 minutes and is independently
gated by the repository variable `ENABLE_EMAIL_RETRY_WORKER == 'true'`.
Daily and weekly digests remain separately gated by
`ENABLE_EMAIL_DIGESTS == 'true'`. Missing or false values leave the respective
job disabled. Do not enable either variable until the production database has
been migrated through 012 and verified, the Gmail app-password and retry
encryption secrets are configured, and the legacy Resend credentials needed
for pending retries are available.
When the retry gate is off, due and quota-deferred deliveries remain in the
ledger until a later worker run.

### Initializing legacy Resend quota counters

This procedure applies only if Resend is selected. Migration 011 creates quota
rows on demand; it does not backfill historical provider usage. Never activate
Resend digest or retry workflows on the assumption that a missing row means
zero usage. Before first Resend activation, keep both workflow variables
disabled and:

1. Read the authoritative Resend account usage for the current UTC day and
   current UTC month, including all traffic that consumes the same account
   quota, not only ConfCal traffic. Reconcile ConfCal's sent and uncertain
   ledger entries against that usage. Account for other senders and any usage
   that occurred while preparing the seed; pause them or include a conservative
   buffer.
2. Record the UTC date and first day of the UTC month used for the snapshots.
   Determine `used_count` from the provider totals. Determine `digest_count`
   from known ConfCal digest sends, including uncertain submissions. If that
   classification cannot be established, conservatively use
   `min(used_count, 85)` for the daily digest count; this can defer digests but
   cannot create extra capacity. Use a reconciled count for monthly
   `digest_count` as well.
3. Have an operator review the source totals, UTC period keys, and proposed
   counts. Insert or update both period rows in one database transaction,
   using those reviewed values and the conflict key
   `(period_type, period_start)`. Preserve the existing counts if the source
   totals cannot be established; do not replace them with zero.
4. Read the rows back and compare them with the reviewed source totals before
   changing any activation variable. Reconcile again immediately before
   activation if any sender remained active.

For the reviewed seed, use a transaction equivalent to the following after
replacing every placeholder with audited values. Keep other senders paused
until the transaction and read-back reconciliation are complete:

```sql
BEGIN;

INSERT INTO public.email_resend_quota_usage (
    period_type,
    period_start,
    used_count,
    digest_count,
    updated_at
)
VALUES
    ('day', DATE '<UTC-DAY>', <DAILY_USED_COUNT>, <DAILY_DIGEST_COUNT>, CURRENT_TIMESTAMP),
    ('month', DATE '<UTC-MONTH-START>', <MONTHLY_USED_COUNT>, <MONTHLY_DIGEST_COUNT>, CURRENT_TIMESTAMP)
ON CONFLICT (period_type, period_start) DO UPDATE
SET used_count = EXCLUDED.used_count,
    digest_count = EXCLUDED.digest_count,
    updated_at = CURRENT_TIMESTAMP;

COMMIT;
```

The counts must be non-negative integers, and each `digest_count` must not
exceed its corresponding `used_count`. If daily digest classification is
uncertain, use `LEAST(<DAILY_USED_COUNT>, 85)` for `DAILY_DIGEST_COUNT`;
conservatively use the reconciled monthly digest count, or
`LEAST(<MONTHLY_USED_COUNT>, 3000)` if it cannot be classified.

The seed operation is a controlled production procedure, not part of migration
011 or application startup. No production quota counts have been read or
seeded as part of this change.

The three production workflows select Gmail SMTP and retain the Resend API
credentials for provider-pinned legacy retries. Retry snapshots retain the
provider used for the original attempt, so keep Resend credentials configured
until pending Resend deliveries have drained.

## Resolving uncertain SMTP deliveries

The retry worker reclaims expired `processing` deliveries through
`EmailDeliveryService.retry_delivery`. An expired SMTP claim is treated as an
unknown outcome and is not submitted again: the SMTP server may have accepted
the message before the worker crashed or failed to update the delivery ledger.
SMTP retry snapshots are processed through Gmail SMTP when SMTP is selected.
A `Message-ID` is correlation data only and is never treated as an SMTP
deduplication guarantee.

Retryable failures known to occur before SMTP message submission, such as a
connection failure before `send_message`, continue to be recorded as retryable
failures. The retry worker retains their encrypted payload and retries them
using the existing backoff. Authentication and permanent SMTP rejections
remain non-retryable. Failures after submission begins that do not receive an
explicit SMTP rejection remain uncertain and are not automatically retried.

Resolve an uncertain delivery by reviewing its ledger entry and the Gmail
account's Sent folder/provider records for the recipient and approximate send
time. A missing message is not proof that Gmail did not accept it. Do not
replay the delivery automatically or assume its `Message-ID` prevents a
duplicate. Reconcile confirmed acceptance through an audited operator process;
if acceptance cannot be established, any new send requires an explicit
duplicate-risk decision. No automatic replay procedure is provided.

## Logging

Workers should emit an execution ID, stream, duration, outcome, aggregate
counts, and safe error categories. Do not log email addresses, unsubscribe
tokens or token-bearing URLs, authorization headers, Resend credentials, SMTP
credentials, retry encryption keys, full provider response bodies, or
encrypted/decrypted email payloads. The unsubscribe access-log filter removes
sensitive query values and email addresses. Provider and database failures
should be diagnosed using exception categories and safe status codes, not raw
exception text.

The existing daily schedule remains 21:30 UTC (03:00 IST), and the weekly
digest remains Monday 03:30 UTC (09:00 IST). The retry worker has its separate
10-minute schedule and activation gate; neither digest schedule or gate is
changed by the retry workflow.
