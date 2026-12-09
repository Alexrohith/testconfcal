import concurrent.futures
import os
import threading
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker


class StagingPostgreSQLIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("CONFCAL_ENV", "").strip().lower() != "staging":
            raise RuntimeError("Set CONFCAL_ENV=staging to run staging integration tests.")

        from app.config import (
            APPROVED_STAGING_PROJECT_REF,
            _validate_staging_database_url,
            _validate_staging_supabase_url,
            load_runtime_config,
        )
        from sqlalchemy.engine import make_url

        config = load_runtime_config()
        project_ref = config.get("CONFCAL_STAGING_PROJECT_REF", "").strip().lower()
        if project_ref != APPROVED_STAGING_PROJECT_REF:
            raise RuntimeError(
                "Staging project reference does not match the approved project."
            )
        _validate_staging_database_url(
            config.get("DATABASE_URL", ""),
            APPROVED_STAGING_PROJECT_REF,
        )
        _validate_staging_supabase_url(
            config.get("SUPABASE_URL", ""),
            APPROVED_STAGING_PROJECT_REF,
        )
        configured_url = make_url(config["DATABASE_URL"])
        if (
            configured_url.get_backend_name() != "postgresql"
            or not configured_url.host
        ):
            raise RuntimeError("Staging database URL does not match the approved project.")

        from app.database import engine

        if engine.url != configured_url or engine.dialect.name != "postgresql":
            raise RuntimeError("The SQLAlchemy engine does not match the validated staging URL.")

        try:
            with engine.connect() as connection:
                identity = connection.execute(
                    text(
                        """
                        SELECT current_database(), current_user,
                               current_setting('TimeZone'),
                               role.rolsuper, role.rolbypassrls
                        FROM pg_roles AS role
                        WHERE role.rolname = current_user
                        """
                    )
                ).one()
        except Exception as exc:
            from scripts.check_database import sanitize_driver_error

            driver_error = getattr(exc, "orig", None) or exc
            error_type, message = sanitize_driver_error(driver_error)
            raise RuntimeError(
                f"Staging preflight failed ({error_type}): {message}"
            ) from None

        if identity[2] != "UTC":
            raise RuntimeError("Staging PostgreSQL session timezone is not UTC.")
        if not (identity[3] or identity[4]):
            raise RuntimeError("Staging integration role lacks required database privileges.")

        cls.engine = engine
        cls.session_factory = sessionmaker(bind=engine, expire_on_commit=False)
        cls.database_name = identity[0]
        cls.database_role = identity[1]
        cls.role_is_superuser = identity[3]
        cls.role_bypasses_rls = identity[4]
        cls.project_identity_verified = True

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "engine"):
            cls.engine.dispose()

    def setUp(self):
        self.marker = uuid4().hex
        self.user_id = uuid4()
        self.user_email = f"phase10c+{self.marker}@example.invalid"
        self._conferences = []
        self._extra_users = []
        self._sync_run = None
        self._quota_periods = []
        self._quota_delivery_ids = []

        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO public.users (id, email, name)
                    VALUES (:id, :email, :name)
                    """
                ),
                {
                    "id": self.user_id,
                    "email": self.user_email,
                    "name": f"Phase 10C {self.marker}",
                },
            )

    def tearDown(self):
        with self.engine.begin() as connection:
            for source, event_id, title, updated_title in self._conferences:
                connection.execute(
                    text(
                        """
                        DELETE FROM public.conferences
                        WHERE source = :source AND event_id = :event_id
                          AND title IN (:title, :updated_title)
                        """
                    ),
                    {
                        "source": source,
                        "event_id": event_id,
                        "title": title,
                        "updated_title": updated_title,
                    },
                )
            if self._sync_run is not None:
                run_id, github_run_id, github_run_attempt = self._sync_run
                connection.execute(
                    text(
                        """
                        DELETE FROM public.sync_runs
                        WHERE id = :id AND source = 'IEEE'
                          AND github_run_id = :github_run_id
                          AND github_run_attempt = :github_run_attempt
                        """
                    ),
                    {
                        "id": run_id,
                        "github_run_id": github_run_id,
                        "github_run_attempt": github_run_attempt,
                    },
                )
            connection.execute(
                text(
                    "DELETE FROM public.users WHERE id = :id AND email = :email"
                ),
                {"id": self.user_id, "email": self.user_email},
            )
            for user_id, email in self._extra_users:
                connection.execute(
                    text(
                        "DELETE FROM public.users WHERE id = :id AND email = :email"
                    ),
                    {"id": user_id, "email": email},
                )
            for period_type, period_start in self._quota_periods:
                connection.execute(
                    text(
                        """
                        DELETE FROM public.email_resend_quota_usage
                        WHERE period_type = :period_type
                          AND period_start = :period_start
                        """
                    ),
                    {
                        "period_type": period_type,
                        "period_start": period_start,
                    },
                )
        if self._quota_periods or self._quota_delivery_ids:
            with self.engine.connect() as connection:
                for period_type, period_start in self._quota_periods:
                    remaining = connection.execute(
                        text(
                            """
                            SELECT count(*)
                            FROM public.email_resend_quota_usage
                            WHERE period_type = :period_type
                              AND period_start = :period_start
                            """
                        ),
                        {
                            "period_type": period_type,
                            "period_start": period_start,
                        },
                    ).scalar_one()
                    if remaining:
                        raise AssertionError(
                            "Staging quota usage cleanup could not be verified."
                        )
                remaining_deliveries = connection.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM public.email_digest_deliveries
                        WHERE user_id = :user_id
                          AND logical_key LIKE :logical_key_prefix
                        """
                    ),
                    {
                        "user_id": self.user_id,
                        "logical_key_prefix": (
                            f"phase10c-quota-{self.marker}-%"
                        ),
                    },
                ).scalar_one()
                if remaining_deliveries:
                    raise AssertionError(
                        "Staging quota delivery cleanup could not be verified."
                    )

    def test_migration_012_gmail_quota_schema_is_installed(self):
        with self.engine.connect() as connection:
            state = connection.execute(
                text(
                    """
                    SELECT
                        to_regclass('public.email_resend_quota_usage') IS NOT NULL,
                        to_regclass('public.email_resend_quota_reservations') IS NOT NULL,
                        to_regclass('public.email_gmail_quota_locks') IS NOT NULL,
                        to_regclass('public.email_gmail_quota_reservations') IS NOT NULL,
                        EXISTS (
                            SELECT 1
                            FROM public.email_gmail_quota_locks
                            WHERE id = 1
                        ),
                        EXISTS (
                            SELECT 1
                            FROM pg_class
                            WHERE oid = 'public.email_resend_quota_usage'::regclass
                              AND relrowsecurity
                        ),
                        EXISTS (
                            SELECT 1
                            FROM pg_class
                            WHERE oid = 'public.email_resend_quota_reservations'::regclass
                              AND relrowsecurity
                        ),
                        EXISTS (
                            SELECT 1
                            FROM pg_class
                            WHERE oid = 'public.email_gmail_quota_locks'::regclass
                              AND relrowsecurity
                        ),
                        EXISTS (
                            SELECT 1
                            FROM pg_class
                            WHERE oid = 'public.email_gmail_quota_reservations'::regclass
                              AND relrowsecurity
                        ),
                        EXISTS (
                            SELECT 1
                            FROM pg_constraint
                            WHERE conname = 'ck_email_digest_deliveries_stream_type'
                              AND conrelid = 'public.email_digest_deliveries'::regclass
                              AND pg_get_constraintdef(oid) LIKE '%transactional%'
                        )
                    """
                )
            ).one()

        self.assertEqual(tuple(state), (True,) * 10)

    def _conference_values(self):
        from scripts.import_conferences import SOURCE_FIELDS

        source = f"PHASE10C_{self.marker[:12]}"
        event_id = (uuid4().int % 2_000_000_000) + 1
        while True:
            with self.engine.connect() as connection:
                exists = connection.execute(
                    text(
                        """
                        SELECT 1 FROM public.conferences
                        WHERE source = :source AND event_id = :event_id
                        """
                    ),
                    {"source": source, "event_id": event_id},
                ).first()
            if exists is None:
                break
            event_id = (uuid4().int % 2_000_000_000) + 1

        title = f"Phase 10C integration {self.marker}"
        self._conferences.append(
            (source, event_id, title, f"Phase 10C updated {self.marker}")
        )
        values = {field: None for field in SOURCE_FIELDS}
        values.update(
            source=source,
            event_id=event_id,
            title=title,
            start_date=date(2040, 5, 1),
            end_date=date(2040, 5, 2),
            last_verified=date.today(),
        )
        return values

    def _cleanup_auth_user_fixtures(self, connection, fixtures):
        for user_id, email in fixtures:
            connection.execute(
                text("DELETE FROM auth.users WHERE id = :id AND email = :email"),
                {"id": user_id, "email": email},
            )
            connection.execute(
                text("DELETE FROM public.users WHERE id = :id AND email = :email"),
                {"id": user_id, "email": email},
            )

        auth_remaining = sum(
            connection.execute(
                text(
                    "SELECT count(*) FROM auth.users "
                    "WHERE id = :id AND email = :email"
                ),
                {"id": user_id, "email": email},
            ).scalar_one()
            for user_id, email in fixtures
        )
        public_remaining = sum(
            connection.execute(
                text(
                    "SELECT count(*) FROM public.users "
                    "WHERE id = :id AND email = :email"
                ),
                {"id": user_id, "email": email},
            ).scalar_one()
            for user_id, email in fixtures
        )
        self.assertEqual(auth_remaining, 0)
        self.assertEqual(public_remaining, 0)

    def test_auth_user_fixture_cleanup_removes_auth_and_public_rows(self):
        user_id = uuid4()
        email = f"phase10c+{uuid4().hex}@example.invalid"
        metadata = (
            '{"full_name":"Phase 10C Cleanup",'
            '"avatar_url":"https://example.invalid/avatar"}'
        )
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO auth.users (id, email, raw_user_meta_data)
                    VALUES (:id, :email, CAST(:metadata AS jsonb))
                    """
                ),
                {"id": user_id, "email": email, "metadata": metadata},
            )
            auth_count = connection.execute(
                text(
                    "SELECT count(*) FROM auth.users "
                    "WHERE id = :id AND email = :email"
                ),
                {"id": user_id, "email": email},
            ).scalar_one()
            public_count = connection.execute(
                text(
                    "SELECT count(*) FROM public.users "
                    "WHERE id = :id AND email = :email"
                ),
                {"id": user_id, "email": email},
            ).scalar_one()
            self.assertEqual(auth_count, 1)
            self.assertEqual(public_count, 1)

            self._cleanup_auth_user_fixtures(connection, [(user_id, email)])

    def test_preflight_is_staging_postgresql_with_utc_and_privileged_role(self):
        self.assertTrue(self.database_name)
        self.assertTrue(self.project_identity_verified)
        self.assertTrue(self.database_role)
        self.assertEqual(self.engine.dialect.name, "postgresql")
        self.assertTrue(self.role_is_superuser or self.role_bypasses_rls)
        with self.engine.connect() as connection:
            timezone_name = connection.execute(
                text("SELECT current_setting('TimeZone')")
            ).scalar_one()
        self.assertEqual(timezone_name, "UTC")

    def test_conference_creation_retrieval_update_and_utc_defaults(self):
        from scripts.import_conferences import upsert_statement

        values = self._conference_values()
        with self.engine.begin() as connection:
            inserted = connection.execute(
                upsert_statement(values, "postgresql")
            ).one()
            self.assertTrue(inserted._mapping["inserted"])
            initial = connection.execute(
                text(
                    """
                    SELECT id, title, created_at, updated_at,
                           abs(extract(epoch FROM (
                               created_at - timezone('UTC', CURRENT_TIMESTAMP)
                           ))) < 5 AS created_at_is_utc
                    FROM public.conferences
                    WHERE source = :source AND event_id = :event_id
                    """
                ),
                {"source": values["source"], "event_id": values["event_id"]},
            ).one()

        self.assertTrue(initial.created_at_is_utc)
        self.assertEqual(initial.title, values["title"])
        values["title"] = f"Phase 10C updated {self.marker}"
        values["city"] = "Integration Test"
        time.sleep(0.02)

        with self.engine.begin() as connection:
            updated = connection.execute(
                upsert_statement(values, "postgresql")
            ).one()
            self.assertFalse(updated._mapping["inserted"])
            retrieved = connection.execute(
                text(
                    """
                    SELECT title, city, created_at, updated_at
                    FROM public.conferences
                    WHERE source = :source AND event_id = :event_id
                    """
                ),
                {"source": values["source"], "event_id": values["event_id"]},
            ).one()

        self.assertEqual(retrieved.title, values["title"])
        self.assertEqual(retrieved.city, "Integration Test")
        self.assertEqual(retrieved.created_at, initial.created_at)
        self.assertGreaterEqual(retrieved.updated_at, initial.updated_at)

    def test_auth_user_provisioning_trigger_and_preference_defaults(self):
        opt_out_user_id = uuid4()
        opt_out_email = f"phase10c+{uuid4().hex}@example.invalid"
        new_user_id = uuid4()
        new_user_email = f"phase10c+{uuid4().hex}@example.invalid"
        metadata = '{"full_name":"Phase 10C Trigger","avatar_url":"https://example.invalid/avatar"}'
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO auth.users (id, email, raw_user_meta_data)
                    VALUES (:id, :email, CAST(:metadata AS jsonb))
                    """
                ),
                {
                    "id": opt_out_user_id,
                    "email": opt_out_email,
                    "metadata": metadata,
                },
            )
            connection.execute(
                text(
                    """
                    UPDATE public.user_email_preferences
                    SET daily_deadline_digest_enabled = FALSE,
                        weekly_new_conference_digest_enabled = FALSE
                    WHERE user_id = :id
                    """
                ),
                {"id": opt_out_user_id},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO auth.users (id, email, raw_user_meta_data)
                    VALUES (:id, :email, CAST(:metadata AS jsonb))
                    """
                ),
                {
                    "id": new_user_id,
                    "email": new_user_email,
                    "metadata": metadata,
                },
            )
            provisioned = connection.execute(
                text(
                    """
                    SELECT email, name, avatar_url
                    FROM public.users WHERE id = :id
                    """
                ),
                {"id": new_user_id},
            ).one()
            preferences = connection.execute(
                text(
                    """
                    SELECT daily_deadline_digest_enabled,
                           weekly_new_conference_digest_enabled
                    FROM public.user_email_preferences WHERE user_id = :id
                    """
                ),
                {"id": new_user_id},
            ).one()
            existing_opt_out = connection.execute(
                text(
                    """
                    SELECT daily_deadline_digest_enabled,
                           weekly_new_conference_digest_enabled
                    FROM public.user_email_preferences WHERE user_id = :id
                    """
                ),
                {"id": opt_out_user_id},
            ).one()
            self._cleanup_auth_user_fixtures(
                connection,
                [
                    (opt_out_user_id, opt_out_email),
                    (new_user_id, new_user_email),
                ],
            )
            self.assertEqual(provisioned.email, new_user_email)
            self.assertEqual(provisioned.name, "Phase 10C Trigger")
            self.assertEqual(provisioned.avatar_url, "https://example.invalid/avatar")
            self.assertTrue(preferences.daily_deadline_digest_enabled)
            self.assertTrue(preferences.weekly_new_conference_digest_enabled)
            self.assertFalse(existing_opt_out.daily_deadline_digest_enabled)
            self.assertFalse(existing_opt_out.weekly_new_conference_digest_enabled)

    def test_email_preference_read_update_and_updated_at_trigger(self):
        from app.email_delivery import (
            get_or_create_email_preferences,
            update_email_preferences,
        )
        from app.models.conference import UserEmailPreference

        with self.session_factory() as session:
            initial = get_or_create_email_preferences(session, self.user_id)
            self.assertTrue(initial.daily_deadline_digest_enabled)
            self.assertTrue(initial.weekly_new_conference_digest_enabled)
            updated = update_email_preferences(
                session,
                self.user_id,
                daily_deadline_digest_enabled=True,
                weekly_new_conference_digest_enabled=False,
            )
            self.assertTrue(updated.daily_deadline_digest_enabled)
            self.assertFalse(updated.weekly_new_conference_digest_enabled)

        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    UPDATE public.user_email_preferences
                    SET updated_at = '2000-01-01 00:00:00+00'
                    WHERE user_id = :id
                    """
                ),
                {"id": self.user_id},
            )
        with self.session_factory() as session:
            stored = session.get(UserEmailPreference, self.user_id)
            self.assertGreater(
                stored.updated_at,
                datetime(2000, 1, 1, tzinfo=timezone.utc),
            )

    def test_delivery_creation_status_transitions_retry_and_expiry_recovery(self):
        from app.email_delivery import (
            claim_email_delivery,
            create_or_get_email_delivery,
            mark_email_delivery_failed,
            mark_email_delivery_sent,
        )
        from app.models.conference import EmailDigestDelivery

        first_time = datetime(2040, 1, 1, tzinfo=timezone.utc)
        retry_time = first_time + timedelta(minutes=10)
        with self.session_factory() as session:
            delivery = create_or_get_email_delivery(
                session,
                self.user_id,
                "daily_deadline",
                f"phase10c-{self.marker}",
            )
            self.assertEqual(delivery.status, "pending")
            first_claim = claim_email_delivery(
                session,
                delivery.id,
                now=first_time,
                lease_duration=timedelta(minutes=1),
            )
            self.assertIsNotNone(first_claim)
            self.assertTrue(
                mark_email_delivery_failed(
                    session,
                    first_claim,
                    "test_transient",
                    "transient",
                    retry_at=retry_time,
                    now=first_time,
                )
            )
            self.assertIsNone(
                claim_email_delivery(
                    session,
                    delivery.id,
                    now=retry_time - timedelta(seconds=1),
                )
            )
            retry_claim = claim_email_delivery(
                session,
                delivery.id,
                now=retry_time,
                lease_duration=timedelta(minutes=1),
            )
            self.assertEqual(retry_claim.attempt_count, 2)
            self.assertTrue(
                mark_email_delivery_sent(
                    session,
                    retry_claim,
                    provider_message_id="phase10c-no-email-sent",
                    now=retry_time,
                )
            )
            stored = session.get(EmailDigestDelivery, delivery.id)
            self.assertEqual(stored.status, "sent")
            self.assertIsNone(stored.claim_token)
            self.assertIsNone(stored.claim_expires_at)

            expiring = create_or_get_email_delivery(
                session,
                self.user_id,
                "weekly_new_conference",
                f"phase10c-expiry-{self.marker}",
            )
            old_claim = claim_email_delivery(
                session,
                expiring.id,
                now=first_time,
                lease_duration=timedelta(minutes=1),
            )
            recovered = claim_email_delivery(
                session,
                expiring.id,
                now=first_time + timedelta(minutes=1),
                lease_duration=timedelta(minutes=1),
            )
            self.assertNotEqual(old_claim.claim_token, recovered.claim_token)
            self.assertEqual(recovered.attempt_count, 2)

    def test_concurrent_claims_are_atomic_across_separate_postgres_connections(self):
        from app.email_delivery import claim_email_delivery, create_or_get_email_delivery

        with self.session_factory() as session:
            delivery = create_or_get_email_delivery(
                session,
                self.user_id,
                "daily_deadline",
                f"phase10c-concurrent-{self.marker}",
            )
            delivery_id = delivery.id

        barrier = threading.Barrier(2)
        claim_time = datetime(2041, 1, 1, tzinfo=timezone.utc)

        def claim():
            with self.session_factory() as session:
                backend_pid = session.execute(
                    text("SELECT pg_backend_pid()")
                ).scalar_one()
                barrier.wait(timeout=15)
                result = claim_email_delivery(
                    session,
                    delivery_id,
                    now=claim_time,
                )
                return backend_pid, result

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(claim) for _ in range(2)]
            outcomes = [future.result(timeout=30) for future in futures]

        backend_pids = [outcome[0] for outcome in outcomes]
        claims = [outcome[1] for outcome in outcomes]
        self.assertEqual(len(set(backend_pids)), 2)
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_concurrent_quota_reservations_are_atomic_across_postgres_connections(self):
        from app.email_delivery import (
            RESEND_DAILY_DIGEST_LIMIT,
            reserve_resend_email_quota,
        )
        from app.models.conference import (
            EmailDigestDelivery,
            EmailResendQuotaUsage,
        )

        quota_time = datetime(
            5000 + int(self.marker[:8], 16) % 4000,
            6,
            15,
            12,
            tzinfo=timezone.utc,
        )
        day_start = quota_time.date()
        month_start = day_start.replace(day=1)
        with self.session_factory() as session:
            if (
                session.get(EmailResendQuotaUsage, ("day", day_start)) is not None
                or session.get(
                    EmailResendQuotaUsage,
                    ("month", month_start),
                )
                is not None
            ):
                self.fail("The isolated staging quota period is already in use.")

        with self.session_factory() as session:
            deliveries = [
                EmailDigestDelivery(
                    user_id=self.user_id,
                    stream_type="daily_deadline",
                    logical_key=f"phase10c-quota-{self.marker}-{index}",
                )
                for index in range(RESEND_DAILY_DIGEST_LIMIT + 4)
            ]
            session.add_all(deliveries)
            session.commit()
            delivery_ids = [delivery.id for delivery in deliveries]
        self._quota_periods = [("day", day_start), ("month", month_start)]
        self._quota_delivery_ids = delivery_ids

        with self.session_factory() as session:
            for delivery_id in delivery_ids[: RESEND_DAILY_DIGEST_LIMIT - 1]:
                result = reserve_resend_email_quota(
                    session,
                    delivery_id,
                    attempt_count=1,
                    priority="digest",
                    now=quota_time,
                )
                self.assertTrue(result.allowed)

        barrier = threading.Barrier(4)

        def reserve(delivery_id):
            with self.session_factory() as session:
                backend_pid = session.execute(
                    text("SELECT pg_backend_pid()")
                ).scalar_one()
                barrier.wait(timeout=15)
                result = reserve_resend_email_quota(
                    session,
                    delivery_id,
                    attempt_count=1,
                    priority="digest",
                    now=quota_time,
                )
                return backend_pid, result.allowed

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = [
                executor.submit(reserve, delivery_id)
                for delivery_id in delivery_ids[
                    RESEND_DAILY_DIGEST_LIMIT - 1 :
                    RESEND_DAILY_DIGEST_LIMIT + 3
                ]
            ]
            outcomes = [future.result(timeout=30) for future in futures]

        backend_pids = [outcome[0] for outcome in outcomes]
        allowed = [outcome[1] for outcome in outcomes]
        self.assertEqual(len(set(backend_pids)), 4)
        self.assertEqual(sum(allowed), 1)

    def test_unsubscribe_token_creation_validation_and_revocation(self):
        from app.email_delivery import update_email_preferences
        from app.email_unsubscribe import (
            hash_unsubscribe_token,
            issue_unsubscribe_token,
            process_unsubscribe_token,
            revoke_unsubscribe_token,
        )
        from app.models.conference import EmailUnsubscribeToken, UserEmailPreference

        now = datetime.now(timezone.utc)
        with self.session_factory() as session:
            update_email_preferences(session, self.user_id, True, True)
            issued = issue_unsubscribe_token(
                session,
                self.user_id,
                "daily_deadline_digest",
                now=now,
            )
            stored = (
                session.query(EmailUnsubscribeToken)
                .filter_by(token_hash=issued.token_hash)
                .one()
            )
            self.assertEqual(stored.token_hash, hash_unsubscribe_token(issued.token))
            self.assertNotEqual(stored.token_hash, issued.token)
            self.assertEqual(
                process_unsubscribe_token(session, issued.token, now=now),
                "unsubscribed",
            )
            session.refresh(stored)
            preference = session.get(UserEmailPreference, self.user_id)
            self.assertFalse(preference.daily_deadline_digest_enabled)
            self.assertTrue(preference.weekly_new_conference_digest_enabled)
            self.assertIsNotNone(stored.revoked_at)
            self.assertEqual(
                process_unsubscribe_token(session, issued.token, now=now),
                "already_unsubscribed",
            )

            revoked = issue_unsubscribe_token(
                session,
                self.user_id,
                "weekly_new_conference_digest",
                now=now,
            )
            self.assertTrue(
                revoke_unsubscribe_token(session, revoked.token_hash, now=now)
            )
            self.assertEqual(
                process_unsubscribe_token(session, revoked.token, now=now),
                "expired_or_invalid",
            )

    def test_sync_run_completion_and_github_run_correlation(self):
        from scripts.sync_ieee import create_sync_run, empty_stats, finish_sync_run

        github_run_id = (uuid4().int % (2**62)) + 1
        github_run_attempt = (uuid4().int % 2_000_000_000) + 1
        run_id = create_sync_run(github_run_id, github_run_attempt)
        self._sync_run = (run_id, github_run_id, github_run_attempt)

        with self.engine.connect() as connection:
            created = connection.execute(
                text(
                    """
                    SELECT source, status, started_at, finished_at,
                           github_run_id, github_run_attempt
                    FROM public.sync_runs WHERE id = :id
                    """
                ),
                {"id": run_id},
            ).one()
        self.assertEqual(created.source, "IEEE")
        self.assertEqual(created.status, "running")
        self.assertIsNone(created.finished_at)
        self.assertEqual(created.github_run_id, github_run_id)
        self.assertEqual(created.github_run_attempt, github_run_attempt)
        self.assertEqual(created.started_at.utcoffset(), timedelta(0))

        finish_sync_run(run_id, "success", empty_stats())
        with self.engine.connect() as connection:
            finished = connection.execute(
                text(
                    """
                    SELECT status, finished_at, github_run_id, github_run_attempt
                    FROM public.sync_runs WHERE id = :id
                    """
                ),
                {"id": run_id},
            ).one()
        self.assertEqual(finished.status, "success")
        self.assertIsNotNone(finished.finished_at)
        self.assertEqual(finished.finished_at.utcoffset(), timedelta(0))
        self.assertEqual(finished.github_run_id, github_run_id)
        self.assertEqual(finished.github_run_attempt, github_run_attempt)

    def test_foreign_keys_and_cascading_delete_behavior(self):
        from app.models.conference import (
            Conference,
            EmailDigestDelivery,
        )

        values = self._conference_values()
        conference = Conference(**values)
        with self.session_factory() as session:
            session.add(conference)
            session.commit()
            session.refresh(conference)
            conference_id = conference.id
            with self.assertRaises(IntegrityError):
                session.add(
                    EmailDigestDelivery(
                        user_id=uuid4(),
                        stream_type="daily_deadline",
                        logical_key=f"invalid-fk-{self.marker}",
                    )
                )
                session.commit()
            session.rollback()

        with self.engine.begin() as connection:
            reminder_id = connection.execute(
                text(
                    """
                    INSERT INTO public.deadline_reminders
                        (user_id, conference_id, days_before)
                    VALUES (:user_id, :conference_id, 7)
                    RETURNING id
                    """
                ),
                {"user_id": self.user_id, "conference_id": conference_id},
            ).scalar_one()
            connection.execute(
                text(
                    """
                    INSERT INTO public.user_notifications
                        (user_id, reminder_id, conference_id, paper_deadline)
                    VALUES (:user_id, :reminder_id, :conference_id, :deadline)
                    """
                ),
                {
                    "user_id": self.user_id,
                    "reminder_id": reminder_id,
                    "conference_id": conference_id,
                    "deadline": date(2040, 4, 1),
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO public.email_digest_deliveries
                        (user_id, stream_type, logical_key)
                    VALUES (:user_id, 'daily_deadline', :logical_key)
                    """
                ),
                {
                    "user_id": self.user_id,
                    "logical_key": f"cascade-{self.marker}",
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO public.email_unsubscribe_tokens
                        (user_id, stream_type, token_hash, expires_at)
                    VALUES (:user_id, 'daily_deadline_digest', :token_hash, :expires_at)
                    """
                ),
                {
                    "user_id": self.user_id,
                    "token_hash": uuid4().hex + uuid4().hex,
                    "expires_at": datetime.now(timezone.utc) + timedelta(days=1),
                },
            )

        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    DELETE FROM public.conferences
                    WHERE source = :source AND event_id = :event_id
                      AND title = :title
                    """
                ),
                {
                    "source": values["source"],
                    "event_id": values["event_id"],
                    "title": values["title"],
                },
            )
            self.assertEqual(
                connection.execute(
                    text(
                        "SELECT count(*) FROM public.deadline_reminders "
                        "WHERE id = :id"
                    ),
                    {"id": reminder_id},
                ).scalar_one(),
                0,
            )

        with self.engine.begin() as connection:
            connection.execute(
                text("DELETE FROM public.users WHERE id = :id AND email = :email"),
                {"id": self.user_id, "email": self.user_email},
            )
            remaining = connection.execute(
                text(
                    """
                    SELECT
                        (SELECT count(*) FROM public.user_email_preferences
                         WHERE user_id = :id) +
                        (SELECT count(*) FROM public.email_digest_deliveries
                         WHERE user_id = :id) +
                        (SELECT count(*) FROM public.email_unsubscribe_tokens
                         WHERE user_id = :id)
                    """
                ),
                {"id": self.user_id},
            ).scalar_one()
            self.assertEqual(remaining, 0)

    def test_rls_effective_role_table_and_sequence_privileges(self):
        other_user_id = uuid4()
        other_email = f"phase10c+{uuid4().hex}@example.invalid"
        self._extra_users.append((other_user_id, other_email))
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO public.users (id, email) VALUES (:id, :email)"
                ),
                {"id": other_user_id, "email": other_email},
            )

        with self.engine.connect() as connection:
            rls = connection.execute(
                text(
                    """
                    SELECT relname, relrowsecurity
                    FROM pg_class
                    WHERE relnamespace = 'public'::regnamespace
                      AND relname = ANY(:tables)
                    """
                ),
                {
                    "tables": [
                        "deadline_reminders",
                        "user_notifications",
                        "user_email_preferences",
                        "email_digest_deliveries",
                        "email_unsubscribe_tokens",
                    ]
                },
            ).all()
            self.assertEqual(len(rls), 5)
            self.assertTrue(all(row.relrowsecurity for row in rls))

            grants = connection.execute(
                text(
                    """
                    SELECT
                        has_table_privilege(
                            'authenticated', 'public.user_email_preferences', 'SELECT'
                        ),
                        has_column_privilege(
                            'authenticated', 'public.user_email_preferences',
                            'daily_deadline_digest_enabled', 'UPDATE'
                        ),
                        has_column_privilege(
                            'authenticated', 'public.user_email_preferences',
                            'weekly_new_conference_digest_enabled', 'INSERT'
                        ),
                        has_table_privilege(
                            'anon', 'public.user_email_preferences', 'SELECT'
                        ),
                        has_table_privilege(
                            'authenticated', 'public.email_digest_deliveries', 'SELECT'
                        ),
                        has_table_privilege(
                            'authenticated', 'public.email_unsubscribe_tokens', 'SELECT'
                        ),
                        has_sequence_privilege(
                            'authenticated', 'public.deadline_reminders_id_seq', 'USAGE'
                        ),
                        has_sequence_privilege(
                            'authenticated', 'public.email_digest_deliveries_id_seq', 'USAGE'
                        ),
                        has_sequence_privilege(
                            'authenticated', 'public.email_unsubscribe_tokens_id_seq', 'USAGE'
                        ),
                        has_sequence_privilege(
                            current_user, 'public.email_digest_deliveries_id_seq', 'USAGE'
                        )
                    """
                )
            ).one()
            self.assertTrue(grants[0])
            self.assertTrue(grants[1])
            self.assertTrue(grants[2])
            self.assertFalse(grants[3])
            self.assertFalse(grants[4])
            self.assertFalse(grants[5])
            self.assertTrue(grants[6])
            self.assertFalse(grants[7])
            self.assertFalse(grants[8])
            self.assertTrue(grants[9])

            connection.commit()
            transaction = connection.begin()
            try:
                connection.exec_driver_sql("SET LOCAL ROLE authenticated")
                connection.execute(
                    text("SELECT set_config('request.jwt.claim.sub', :id, true)"),
                    {"id": str(self.user_id)},
                )
                visible_ids = set(
                    connection.execute(
                        text(
                            """
                            SELECT user_id FROM public.user_email_preferences
                            WHERE user_id IN (:own_id, :other_id)
                            """
                        ),
                        {"own_id": self.user_id, "other_id": other_user_id},
                    ).scalars()
                )
            finally:
                transaction.rollback()
        self.assertEqual(visible_ids, {self.user_id})

        with self.engine.begin() as connection:
            connection.execute(
                text("DELETE FROM public.users WHERE id = :id AND email = :email"),
                {"id": other_user_id, "email": other_email},
            )


if __name__ == "__main__":
    unittest.main()
