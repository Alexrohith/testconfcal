import os
import re
import unittest
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urlsplit
from uuid import UUID, uuid4


EXPECTED_STAGING_PROJECT_REF = "cvzztniofwemqpoevbbt"
RECIPIENT_IDS_ENV = "CONFCAL_STAGING_WORKER_RECIPIENT_IDS"
FIXTURE_SOURCE = "confcal_staging_worker_test"


def _sanitize_database_errors(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        from sqlalchemy.exc import SQLAlchemyError

        try:
            return function(*args, **kwargs)
        except SQLAlchemyError:
            raise RuntimeError(
                "Staging worker validation failed with a database error."
            ) from None

    return wrapped


def require_staging_worker_config(
    environ: Mapping[str, str] | None = None,
    config_loader: Callable[[], Mapping[str, str]] | None = None,
) -> Mapping[str, str]:
    source = os.environ if environ is None else environ
    if source.get("CONFCAL_ENV", "").strip().lower() != "staging":
        raise RuntimeError("Staging worker validation requires CONFCAL_ENV=staging.")

    if config_loader is None:
        from app.config import load_runtime_config

        config_loader = load_runtime_config

    config = config_loader()
    project_ref = config.get("CONFCAL_STAGING_PROJECT_REF", "").strip().lower()
    if project_ref != EXPECTED_STAGING_PROJECT_REF:
        raise RuntimeError("Staging project reference does not match the approved project.")

    from sqlalchemy.engine import make_url

    from app.config import (
        _validate_staging_database_url,
        _validate_staging_supabase_url,
    )

    database_url = config.get("DATABASE_URL", "")
    supabase_url = config.get("SUPABASE_URL", "")
    from sqlalchemy.exc import ArgumentError

    try:
        parsed_database_url = make_url(database_url)
    except (ArgumentError, TypeError):
        raise RuntimeError("Staging database URL is invalid.") from None
    if parsed_database_url.get_backend_name() != "postgresql":
        raise RuntimeError("Staging worker validation requires PostgreSQL.")

    _validate_staging_database_url(database_url, EXPECTED_STAGING_PROJECT_REF)
    if not _database_url_targets_pinned_project(
        database_url,
        EXPECTED_STAGING_PROJECT_REF,
    ):
        raise RuntimeError("Staging database URL does not target the approved project.")
    _validate_staging_supabase_url(supabase_url, EXPECTED_STAGING_PROJECT_REF)
    parsed_supabase_url = urlsplit(supabase_url)
    if (
        parsed_supabase_url.path not in ("", "/")
        or parsed_supabase_url.query
        or parsed_supabase_url.fragment
    ):
        raise RuntimeError("Staging Supabase URL must be the project API root.")
    return config


def _database_url_targets_pinned_project(
    database_url: str,
    project_ref: str,
) -> bool:
    from sqlalchemy.engine import make_url

    parsed_url = make_url(database_url)
    hostname = (parsed_url.host or "").lower()
    if hostname == f"db.{project_ref}.supabase.co":
        return True
    username_parts = re.split(
        r"[^a-z0-9]+",
        (parsed_url.username or "").lower(),
    )
    return (
        hostname.endswith(".pooler.supabase.com")
        and project_ref in username_parts
    )


def parse_disposable_recipient_ids(
    value: str | None,
) -> frozenset[UUID]:
    if value is None or not value.strip():
        raise RuntimeError("A disposable staging recipient allowlist is required.")
    try:
        parsed_ids = [
            UUID(item.strip())
            for item in value.split(",")
            if item.strip()
        ]
    except (AttributeError, ValueError):
        raise RuntimeError("The staging recipient allowlist is invalid.") from None
    recipient_ids = frozenset(parsed_ids)
    if not recipient_ids:
        raise RuntimeError("A disposable staging recipient allowlist is required.")
    if len(recipient_ids) != len(parsed_ids):
        raise RuntimeError("The staging recipient allowlist contains duplicates.")
    return recipient_ids


class _FakeResponse:
    def __init__(self, status_code: int, body: dict[str, str]):
        self.status_code = status_code
        self._body = body

    def json(self) -> dict[str, str]:
        return self._body


class _FakeEmailTransport:
    def __init__(self, expected_url: str):
        self._expected_url = expected_url
        self.calls = 0

    def __call__(self, url: str, **_kwargs):
        del _kwargs
        if url != self._expected_url:
            raise AssertionError("Unexpected email transport endpoint.")
        self.calls += 1
        if self.calls == 1:
            return _FakeResponse(500, {})
        return _FakeResponse(200, {"id": f"fake-message-{self.calls}"})


class _ScopedStagingEmailService:
    is_staging_test_transport = True

    def __init__(self, db, delegate, delivery_model, recipient_user_ids):
        self._db = db
        self._delegate = delegate
        self._delivery_model = delivery_model
        self._recipient_user_ids = frozenset(recipient_user_ids)
        self.allowed_delivery_ids = frozenset()

    def send_daily_deadline_digest(self, user_id, *args, **kwargs):
        self._require_recipient(user_id)
        return self._delegate.send_daily_deadline_digest(
            user_id,
            *args,
            **kwargs,
        )

    def send_weekly_new_conference_digest(self, user_id, *args, **kwargs):
        self._require_recipient(user_id)
        return self._delegate.send_weekly_new_conference_digest(
            user_id,
            *args,
            **kwargs,
        )

    def retry_delivery(self, delivery_id, *args, **kwargs):
        if delivery_id not in self.allowed_delivery_ids:
            raise RuntimeError("Retry delivery is outside the disposable scope.")
        from sqlalchemy import select

        user_id = self._db.execute(
            select(self._delivery_model.user_id).where(
                self._delivery_model.id == delivery_id
            )
        ).scalar_one_or_none()
        self._require_recipient(user_id)
        return self._delegate.retry_delivery(delivery_id, *args, **kwargs)

    def _require_recipient(self, user_id):
        if user_id not in self._recipient_user_ids:
            raise RuntimeError("Email recipient is outside the disposable scope.")


class StagingWorkerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = require_staging_worker_config()
        cls.recipient_user_ids = parse_disposable_recipient_ids(
            os.environ.get(RECIPIENT_IDS_ENV)
        )

        from sqlalchemy import text
        from sqlalchemy.exc import SQLAlchemyError
        from sqlalchemy.engine import make_url

        from app.database import engine

        configured_database_url = make_url(config["DATABASE_URL"])
        if (
            engine.dialect.name != "postgresql"
            or engine.url != configured_database_url
        ):
            raise RuntimeError("The worker engine does not match the validated staging URL.")

        try:
            with engine.connect() as connection:
                transaction = connection.begin()
                try:
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    identity = connection.execute(
                        text(
                            "SELECT current_database(), "
                            "current_setting('TimeZone')"
                        )
                    ).one()
                finally:
                    if transaction.is_active:
                        transaction.rollback()
        except SQLAlchemyError:
            raise RuntimeError("Staging database identity verification failed.") from None

        expected_database_name = configured_database_url.database
        if (
            not expected_database_name
            or identity[0] != expected_database_name
            or identity[1].strip().lower() not in {"utc", "etc/utc"}
        ):
            raise RuntimeError("The connected database is not the expected UTC staging database.")

        from app.models.conference import (
            Conference,
            EmailDigestDelivery,
            EmailUnsubscribeToken,
            User,
            UserEmailPreference,
        )

        from scripts.retry_email_deliveries import process_email_delivery_retries
        from scripts.send_daily_deadline_digests import process_daily_deadline_digests
        from scripts.send_weekly_new_conference_digests import (
            process_weekly_new_conference_digests,
        )

        cls.engine = engine
        cls.Conference = Conference
        cls.EmailDigestDelivery = EmailDigestDelivery
        cls.EmailUnsubscribeToken = EmailUnsubscribeToken
        cls.User = User
        cls.UserEmailPreference = UserEmailPreference
        cls.process_email_delivery_retries = staticmethod(
            process_email_delivery_retries
        )
        cls.process_daily_deadline_digests = staticmethod(
            process_daily_deadline_digests
        )
        cls.process_weekly_new_conference_digests = staticmethod(
            process_weekly_new_conference_digests
        )

    @classmethod
    def tearDownClass(cls):
        engine = getattr(cls, "engine", None)
        if engine is not None:
            engine.dispose()

    @_sanitize_database_errors
    def setUp(self):
        from sqlalchemy import select
        from sqlalchemy.orm import Session

        self._connection = self.engine.connect()
        self._outer_transaction = self._connection.begin()
        self._connection.exec_driver_sql(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
        )
        self._db = Session(
            bind=self._connection,
            join_transaction_mode="create_savepoint",
        )
        self._preference_snapshot = {}
        self._initial_token_hashes = set()
        self._created_token_hashes = set()
        self._logical_keys = set()
        self._conference_id = None
        self._event_id = None
        self._github_run_id = None
        self._outer_was_active_after_workers = None
        self.addCleanup(self._rollback_and_verify_cleanup)

        found_user_ids = set(
            self._db.execute(
                select(self.User.id).where(
                    self.User.id.in_(self.recipient_user_ids)
                )
            ).scalars()
        )
        if found_user_ids != set(self.recipient_user_ids):
            raise RuntimeError("A disposable recipient is not provisioned in staging.")

        for user_id in self.recipient_user_ids:
            preference = self._db.get(self.UserEmailPreference, user_id)
            self._preference_snapshot[user_id] = (
                None
                if preference is None
                else (
                    preference.daily_deadline_digest_enabled,
                    preference.weekly_new_conference_digest_enabled,
                )
            )

        self._initial_token_hashes = set(
            self._db.execute(
                select(self.EmailUnsubscribeToken.token_hash).where(
                    self.EmailUnsubscribeToken.user_id.in_(
                        self.recipient_user_ids
                    )
                )
            ).scalars()
        )

    @_sanitize_database_errors
    def test_scoped_digest_and_retry_workers_rollback_cleanly(self):
        from cryptography.fernet import Fernet
        from sqlalchemy import select, text
        from unittest.mock import patch

        from app.email_service import RESEND_API_URL, ResendEmailDeliveryService

        marker = uuid4().hex
        self._event_id = 1 + uuid4().int % (2**31 - 1)
        recipient_user_id = sorted(self.recipient_user_ids, key=str)[0]
        processing_date = date(2090, 1, 1) + timedelta(
            days=uuid4().int % 3650
        )
        now = datetime.now(timezone.utc)
        daily_key = f"daily:{processing_date.isoformat()}"
        self._logical_keys.add(daily_key)

        existing_conference = self._db.execute(
            select(self.Conference.id).where(
                self.Conference.source == FIXTURE_SOURCE,
                self.Conference.event_id == self._event_id,
            )
        ).first()
        if existing_conference is not None:
            raise RuntimeError("The disposable conference fixture key already exists.")
        existing_delivery = self._db.execute(
            select(self.EmailDigestDelivery.id).where(
                self.EmailDigestDelivery.user_id.in_(
                    self.recipient_user_ids
                ),
                self.EmailDigestDelivery.stream_type == "daily_deadline",
                self.EmailDigestDelivery.logical_key == daily_key,
            )
        ).first()
        if existing_delivery is not None:
            raise RuntimeError("The disposable daily fixture key already exists.")

        for user_id in self.recipient_user_ids:
            preference = self._db.get(self.UserEmailPreference, user_id)
            if preference is None:
                preference = self.UserEmailPreference(user_id=user_id)
                self._db.add(preference)
            preference.daily_deadline_digest_enabled = True
            preference.weekly_new_conference_digest_enabled = True

        conference_created_at = (now - timedelta(minutes=2)).replace(tzinfo=None)
        conference = self.Conference(
            source=FIXTURE_SOURCE,
            event_id=self._event_id,
            title=f"Disposable worker fixture {marker}",
            start_date=processing_date + timedelta(days=30),
            end_date=processing_date + timedelta(days=32),
            paper_deadline=processing_date + timedelta(days=1),
            website="https://conference.example.invalid",
            created_at=conference_created_at,
            updated_at=conference_created_at,
        )
        self._db.add(conference)
        self._db.flush()
        self._conference_id = conference.id
        self._db.execute(
            text(
                "INSERT INTO saved_conferences (user_id, conference_id) "
                "VALUES (:user_id, :conference_id)"
            ),
            {
                "user_id": recipient_user_id,
                "conference_id": self._conference_id,
            },
        )

        self._github_run_id = 1 + uuid4().int % (2**63 - 1)
        existing_sync_run = self._db.execute(
            text(
                "SELECT 1 FROM sync_runs WHERE github_run_id = :github_run_id"
            ),
            {"github_run_id": self._github_run_id},
        ).first()
        if existing_sync_run is not None:
            raise RuntimeError("The disposable sync-run fixture key already exists.")
        sync_run = self._db.execute(
            text(
                "INSERT INTO sync_runs "
                "(source, status, started_at, finished_at, "
                "github_run_id, github_run_attempt) "
                "VALUES ('IEEE', 'success', :started_at, :finished_at, "
                ":github_run_id, 1) RETURNING id"
            ),
            {
                "started_at": now - timedelta(minutes=5),
                "finished_at": now - timedelta(minutes=1),
                "github_run_id": self._github_run_id,
            },
        ).scalar_one()
        weekly_key = f"weekly:sync:{sync_run}"
        self._logical_keys.add(weekly_key)

        def forbidden_resend_request(*_args, **_kwargs):
            del _args, _kwargs
            raise AssertionError("Real Resend HTTP transport is blocked.")

        fake_transport = _FakeEmailTransport(RESEND_API_URL)
        with (
            patch(
                "app.email_service.requests.post",
                side_effect=forbidden_resend_request,
            ) as blocked_post,
            patch(
                "requests.sessions.Session.request",
                side_effect=forbidden_resend_request,
            ) as blocked_request,
        ):
            delegate = ResendEmailDeliveryService(
                self._db,
                api_key="staging-test-only",
                from_email="noreply@example.invalid",
                post=fake_transport,
                retry_base=timedelta(seconds=1),
                retry_max=timedelta(minutes=1),
                retry_encryption_key=Fernet.generate_key().decode("ascii"),
                retry_encryption_previous_keys=(),
            )
            self.assertIs(delegate._post, fake_transport)
            email_service = _ScopedStagingEmailService(
                self._db,
                delegate,
                self.EmailDigestDelivery,
                self.recipient_user_ids,
            )

            daily_summary = self.process_daily_deadline_digests(
                self._db,
                processing_date=processing_date,
                email_service=email_service,
                app_url="https://confcal-staging.example.invalid",
                now=now,
                recipient_user_ids=self.recipient_user_ids,
            )
            self.assertTrue(self._outer_transaction.is_active)
            self.assertEqual(daily_summary.digests_attempted, 1)

            weekly_summary = self.process_weekly_new_conference_digests(
                self._db,
                email_service=email_service,
                app_url="https://confcal-staging.example.invalid",
                expected_sync_workflow_run_id=self._github_run_id,
                expected_sync_workflow_run_attempt=1,
                now=now,
                recipient_user_ids=self.recipient_user_ids,
            )
            self.assertTrue(self._outer_transaction.is_active)
            self.assertEqual(weekly_summary.new_conferences, 1)
            self.assertEqual(
                weekly_summary.digests_attempted,
                len(self.recipient_user_ids),
            )

            daily_delivery = self._db.execute(
                select(self.EmailDigestDelivery).where(
                    self.EmailDigestDelivery.user_id == recipient_user_id,
                    self.EmailDigestDelivery.stream_type == "daily_deadline",
                    self.EmailDigestDelivery.logical_key == daily_key,
                )
            ).scalar_one()
            retry_time = now + timedelta(hours=1)
            decoy_key = f"retry-decoy:{marker}"
            self._logical_keys.add(decoy_key)
            decoy_delivery = self.EmailDigestDelivery(
                user_id=recipient_user_id,
                stream_type="daily_deadline",
                logical_key=decoy_key,
                status="failed",
                attempt_count=1,
                next_attempt_at=retry_time - timedelta(minutes=1),
                last_error_category="unknown",
            )
            self._db.add(decoy_delivery)
            self._db.flush()

            email_service.allowed_delivery_ids = frozenset(
                {daily_delivery.id}
            )
            retry_summary = self.process_email_delivery_retries(
                self._db,
                email_service=email_service,
                now=retry_time,
                delivery_ids=frozenset({daily_delivery.id}),
                recipient_user_ids=self.recipient_user_ids,
            )
            self.assertTrue(self._outer_transaction.is_active)
            self.assertEqual(retry_summary.eligible_deliveries, 1)
            self.assertEqual(retry_summary.processed_deliveries, 1)
            self.assertEqual(retry_summary.sent, 1)
            self.assertEqual(
                fake_transport.calls,
                len(self.recipient_user_ids) + 2,
            )
            self.assertEqual(blocked_post.call_count, 0)
            self.assertEqual(blocked_request.call_count, 0)

        current_token_hashes = set(
            self._db.execute(
                select(self.EmailUnsubscribeToken.token_hash).where(
                    self.EmailUnsubscribeToken.user_id.in_(
                        self.recipient_user_ids
                    )
                )
            ).scalars()
        )
        self._created_token_hashes = (
            current_token_hashes - self._initial_token_hashes
        )
        self._outer_was_active_after_workers = self._outer_transaction.is_active
        self.assertTrue(self._outer_was_active_after_workers)

    def _rollback_and_verify_cleanup(self):
        from sqlalchemy.exc import SQLAlchemyError

        try:
            self._rollback_and_verify_cleanup_inner()
        except SQLAlchemyError:
            try:
                self._force_rollback()
            except SQLAlchemyError:
                raise RuntimeError(
                    "Staging worker transaction rollback could not be verified."
                ) from None
            raise RuntimeError(
                "Staging worker cleanup verification failed with a database error."
            ) from None

    def _force_rollback(self):
        try:
            if self._db is not None:
                self._db.close()
        finally:
            try:
                if (
                    self._outer_transaction is not None
                    and self._outer_transaction.is_active
                ):
                    self._outer_transaction.rollback()
            finally:
                if self._connection is not None:
                    self._connection.close()

    def _rollback_and_verify_cleanup_inner(self):
        if self._connection is None:
            return

        if (
            self._db is not None
            and self._outer_transaction is not None
            and self._outer_transaction.is_active
        ):
            from sqlalchemy import select

            current_token_hashes = set(
                self._db.execute(
                    select(self.EmailUnsubscribeToken.token_hash).where(
                        self.EmailUnsubscribeToken.user_id.in_(
                            self.recipient_user_ids
                        )
                    )
                ).scalars()
            )
            self._created_token_hashes = (
                current_token_hashes - self._initial_token_hashes
            )

        transaction_was_active = (
            self._outer_transaction is not None
            and self._outer_transaction.is_active
        )
        if self._db is not None:
            self._db.close()
        if transaction_was_active:
            self._outer_transaction.rollback()
        self._connection.close()

        if self._outer_transaction is None:
            return

        from sqlalchemy import func, select, text

        with self.engine.connect() as audit_connection:
            audit_transaction = audit_connection.begin()
            try:
                audit_connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                if self._event_id is not None:
                    conference_count = audit_connection.execute(
                        select(func.count()).select_from(self.Conference).where(
                            self.Conference.source == FIXTURE_SOURCE,
                            self.Conference.event_id == self._event_id,
                        )
                    ).scalar_one()
                    self.assertEqual(conference_count, 0)
                if self._conference_id is not None:
                    saved_count = audit_connection.execute(
                        text(
                            "SELECT COUNT(*) FROM saved_conferences "
                            "WHERE conference_id = :conference_id"
                        ),
                        {"conference_id": self._conference_id},
                    ).scalar_one()
                    self.assertEqual(saved_count, 0)
                if self._github_run_id is not None:
                    sync_count = audit_connection.execute(
                        text(
                            "SELECT COUNT(*) FROM sync_runs "
                            "WHERE github_run_id = :github_run_id"
                        ),
                        {"github_run_id": self._github_run_id},
                    ).scalar_one()
                    self.assertEqual(sync_count, 0)
                if self._logical_keys:
                    delivery_count = audit_connection.execute(
                        select(func.count())
                        .select_from(self.EmailDigestDelivery)
                        .where(
                            self.EmailDigestDelivery.logical_key.in_(
                                self._logical_keys
                            )
                        )
                    ).scalar_one()
                    self.assertEqual(delivery_count, 0)
                if self._created_token_hashes:
                    token_count = audit_connection.execute(
                        select(func.count())
                        .select_from(self.EmailUnsubscribeToken)
                        .where(
                            self.EmailUnsubscribeToken.token_hash.in_(
                                self._created_token_hashes
                            )
                        )
                    ).scalar_one()
                    self.assertEqual(token_count, 0)

                preference_rows = audit_connection.execute(
                    select(
                        self.UserEmailPreference.user_id,
                        self.UserEmailPreference.daily_deadline_digest_enabled,
                        self.UserEmailPreference.weekly_new_conference_digest_enabled,
                    ).where(
                        self.UserEmailPreference.user_id.in_(
                            self.recipient_user_ids
                        )
                    )
                ).all()
                current_preferences = {
                    row.user_id: (
                        row.daily_deadline_digest_enabled,
                        row.weekly_new_conference_digest_enabled,
                    )
                    for row in preference_rows
                }
                for user_id, snapshot in self._preference_snapshot.items():
                    self.assertEqual(current_preferences.get(user_id), snapshot)
            finally:
                if audit_transaction.is_active:
                    audit_transaction.rollback()

        if not transaction_was_active:
            raise AssertionError(
                "Staging worker transaction ended before explicit rollback."
            )


if __name__ == "__main__":
    raise SystemExit(
        "Run only with the dedicated staging worker integration test selector."
    )
