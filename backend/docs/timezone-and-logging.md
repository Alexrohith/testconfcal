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

## Logging

Workers should emit an execution ID, stream, duration, outcome, aggregate
counts, and safe error categories. Do not log email addresses, unsubscribe
tokens or token-bearing URLs, authorization headers, Resend credentials,
retry encryption keys, full provider response bodies, or encrypted/decrypted
email payloads. The unsubscribe access-log filter removes sensitive query
values and email addresses. Provider and database failures should be diagnosed
using exception categories and safe status codes, not raw exception text.

The existing daily schedule remains 21:30 UTC (03:00 IST), and the weekly
digest remains Monday 03:30 UTC (09:00 IST). This phase does not change either
schedule or add retry scheduling.
