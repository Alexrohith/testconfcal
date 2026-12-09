import concurrent.futures
import tempfile
import threading
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from cryptography.fernet import Fernet
from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    String,
    Table,
    create_engine,
    text,
)
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.email_service import ResendEmailDeliveryService
from app.models.conference import (
    Conference,
    EmailDigestDelivery,
    EmailResendQuotaReservation,
    EmailResendQuotaUsage,
    EmailUnsubscribeToken,
    User,
    UserEmailPreference,
)
from scripts.send_weekly_new_conference_digests import (
    SuccessfulSyncRequiredError,
    _is_utc_timezone,
    _sync_finished_at_utc,
    process_weekly_new_conference_digests,
    weekly_reporting_period,
)


class _BarrierWeeklyEmailService:
    def __init__(self, service, barrier):
        self._service = service
        self._barrier = barrier

    def send_weekly_new_conference_digest(self, *args, **kwargs):
        self._barrier.wait(timeout=10)
        return self._service.send_weekly_new_conference_digest(*args, **kwargs)


class WeeklyNewConferenceDigestWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        database_path = (
            Path(self.temporary_directory.name) / "weekly-digest-tests.sqlite"
        )
        self.engine = create_engine(
            URL.create("sqlite", database=str(database_path)),
            connect_args={"check_same_thread": False, "timeout": 15},
        )
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

        categories_table = Table(
            "categories",
            Base.metadata,
            Column("id", Integer, primary_key=True),
            Column("name", String, nullable=False),
            Column("display_name", String, nullable=False),
            extend_existing=True,
        )
        conference_categories_table = Table(
            "conference_categories",
            Base.metadata,
            Column("conference_id", Integer, primary_key=True),
            Column("category_id", Integer, primary_key=True),
            extend_existing=True,
        )
        sync_runs_table = Table(
            "sync_runs",
            Base.metadata,
            Column("id", Integer, primary_key=True),
            Column("source", String, nullable=False),
            Column("status", String, nullable=False),
            Column("started_at", DateTime(timezone=True), nullable=False),
            Column("finished_at", DateTime(timezone=True)),
            Column("github_run_id", Integer),
            Column("github_run_attempt", Integer),
            extend_existing=True,
        )
        User.__table__.create(self.engine)
        categories_table.create(self.engine)
        conference_categories_table.create(self.engine)
        sync_runs_table.create(self.engine)
        Conference.__table__.create(self.engine)
        UserEmailPreference.__table__.create(self.engine)
        EmailDigestDelivery.__table__.create(self.engine)
        EmailResendQuotaUsage.__table__.create(self.engine)
        EmailResendQuotaReservation.__table__.create(self.engine)
        EmailUnsubscribeToken.__table__.create(self.engine)

        self.db = self.Session()
        self.now = datetime(2030, 1, 10, 12, 0, tzinfo=timezone.utc)
        self.sync_run_id = 1
        self.sync_workflow_run_id = 901
        self.sync_workflow_run_attempt = 1
        self.retry_encryption_key = Fernet.generate_key().decode("ascii")
        self.db.execute(
            text(
                "INSERT INTO sync_runs "
                "(id, source, status, started_at, finished_at, "
                "github_run_id, github_run_attempt) "
                "VALUES (:id, 'IEEE', 'success', :started_at, :finished_at, "
                ":github_run_id, :github_run_attempt)"
            ),
            {
                "id": self.sync_run_id,
                "started_at": self.now - timedelta(minutes=5),
                "finished_at": self.now,
                "github_run_id": self.sync_workflow_run_id,
                "github_run_attempt": self.sync_workflow_run_attempt,
            },
        )
        self.db.commit()
        self.period = weekly_reporting_period(self.sync_run_id, self.now)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.temporary_directory.cleanup()

    def add_user(
        self,
        enabled=True,
        email="user@example.test",
        name="Taylor",
        user_id=None,
    ):
        user_id = user_id or uuid4()
        self.db.execute(
            text("INSERT INTO users (id, email, name) VALUES (:id, :email, :name)"),
            {"id": user_id.hex, "email": email, "name": name},
        )
        self.db.add(
            UserEmailPreference(
                user_id=user_id,
                daily_deadline_digest_enabled=False,
                weekly_new_conference_digest_enabled=enabled,
            )
        )
        self.db.commit()
        return user_id

    def add_conference(
        self,
        conference_id,
        title=None,
        created_at=None,
        updated_at=None,
        website="https://conference.example",
        start_date=date(2031, 5, 1),
        end_date=date(2031, 5, 3),
        paper_deadline=date(2031, 2, 1),
    ):
        created_at = created_at or (
            self.period.end_utc.replace(tzinfo=None) - timedelta(hours=1)
        )
        updated_at = updated_at or created_at
        self.db.add(
            Conference(
                id=conference_id,
                source="IEEE",
                event_id=conference_id + 1000,
                title=title or f"Conference {conference_id}",
                start_date=start_date,
                end_date=end_date,
                paper_deadline=paper_deadline,
                website=website,
                created_at=created_at,
                updated_at=updated_at,
            )
        )
        self.db.commit()

    def add_category(self, conference_id, category_id, name, display_name):
        self.db.execute(
            text(
                "INSERT INTO categories (id, name, display_name) "
                "VALUES (:id, :name, :display_name)"
            ),
            {"id": category_id, "name": name, "display_name": display_name},
        )
        self.db.execute(
            text(
                "INSERT INTO conference_categories (conference_id, category_id) "
                "VALUES (:conference_id, :category_id)"
            ),
            {"conference_id": conference_id, "category_id": category_id},
        )
        self.db.commit()

    def update_sync_run(
        self,
        started_at,
        finished_at,
        status="success",
        github_run_id=None,
        github_run_attempt=None,
    ):
        self.db.execute(
            text(
                "UPDATE sync_runs "
                "SET started_at = :started_at, finished_at = :finished_at, "
                "status = :status, github_run_id = :github_run_id, "
                "github_run_attempt = :github_run_attempt WHERE id = :id"
            ),
            {
                "id": self.sync_run_id,
                "started_at": started_at,
                "finished_at": finished_at,
                "status": status,
                "github_run_id": (
                    self.sync_workflow_run_id
                    if github_run_id is None
                    else github_run_id
                ),
                "github_run_attempt": (
                    self.sync_workflow_run_attempt
                    if github_run_attempt is None
                    else github_run_attempt
                ),
            },
        )
        self.db.commit()
        self.now = finished_at

    @staticmethod
    def accepted_response(message_id="re_weekly_digest_123"):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"id": message_id}
        return response

    @staticmethod
    def rate_limited_response():
        response = Mock()
        response.status_code = 429
        return response

    def create_service(self, post, db=None, **kwargs):
        return ResendEmailDeliveryService(
            db or self.db,
            api_key="re_test_key_never_real",
            from_email="ConfCal Test <digest@confcal.example>",
            post=post,
            retry_encryption_key=self.retry_encryption_key,
            retry_base=timedelta(seconds=30),
            retry_max=timedelta(minutes=2),
            **kwargs,
        )

    def run_worker(self, post, **kwargs):
        service_options = kwargs.pop("service_options", {})
        expected_run_id = kwargs.pop(
            "expected_sync_workflow_run_id",
            self.sync_workflow_run_id,
        )
        expected_run_attempt = kwargs.pop(
            "expected_sync_workflow_run_attempt",
            self.sync_workflow_run_attempt,
        )
        now = kwargs.pop("now", self.now + timedelta(seconds=1))
        service = self.create_service(post, **service_options)
        return process_weekly_new_conference_digests(
            self.db,
            email_service=service,
            app_url="https://confcal.example",
            expected_sync_workflow_run_id=expected_run_id,
            expected_sync_workflow_run_attempt=expected_run_attempt,
            now=now,
            **kwargs,
        )

    def test_new_conferences_include_dates_categories_deadlines_and_links(self):
        self.add_user(email="researcher@example.test", name="Morgan")
        self.add_conference(1, title="New Systems Conference")
        self.add_conference(
            2,
            title="New Vision Conference",
            start_date=date(2031, 6, 2),
            end_date=date(2031, 6, 4),
            paper_deadline=date(2031, 3, 10),
        )
        self.add_category(1, 10, "systems", "Systems")
        self.add_category(1, 11, "ai", "Artificial Intelligence")
        post = Mock(return_value=self.accepted_response())

        summary = self.run_worker(post)

        self.assertEqual(summary.new_conferences, 2)
        self.assertEqual(summary.digests_sent, 1)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["to"], ["researcher@example.test"])
        self.assertIn("Morgan", payload["html"])
        self.assertIn("New Systems Conference", payload["html"])
        self.assertIn("New Vision Conference", payload["html"])
        self.assertIn("Artificial Intelligence", payload["html"])
        self.assertIn("Systems", payload["html"])
        self.assertIn("May 1, 2031", payload["html"])
        self.assertIn("February 1, 2031", payload["html"])
        self.assertIn("https://confcal.example/conferences/1", payload["html"])
        self.assertIn("https://conference.example", payload["html"])
        self.assertIn("New Systems Conference", payload["text"])
        self.assertIn("Artificial Intelligence", payload["text"])
        post.assert_called_once()

    def test_old_conference_updated_in_period_is_not_treated_as_new(self):
        user_id = self.add_user()
        period_start = self.period.start_utc.replace(tzinfo=None)
        self.add_conference(
            1,
            title="Existing but Updated Conference",
            created_at=period_start - timedelta(seconds=1),
            updated_at=period_start + timedelta(days=2),
        )
        post = Mock(return_value=self.accepted_response())

        summary = self.run_worker(post)

        self.assertEqual(summary.new_conferences, 0)
        self.assertEqual(summary.users_without_new_conferences, 1)
        self.assertEqual(summary.digests_attempted, 0)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)
        post.assert_not_called()

    def test_reporting_period_includes_start_and_excludes_end(self):
        period_start = self.period.start_utc.replace(tzinfo=None)
        period_end = self.period.end_utc.replace(tzinfo=None)
        self.add_user()
        self.add_conference(
            1,
            title="At Inclusive Start",
            created_at=period_start,
        )
        self.add_conference(
            2,
            title="Inside Period",
            created_at=period_end - timedelta(microseconds=1),
        )
        self.add_conference(
            3,
            title="Just Before Period",
            created_at=period_start - timedelta(microseconds=1),
            updated_at=period_start + timedelta(hours=1),
        )
        self.add_conference(
            4,
            title="At Exclusive End",
            created_at=period_end,
            updated_at=period_end + timedelta(hours=1),
        )
        post = Mock(return_value=self.accepted_response())

        summary = self.run_worker(post)

        self.assertEqual(summary.new_conferences, 2)
        html = post.call_args.kwargs["json"]["html"]
        self.assertIn("At Inclusive Start", html)
        self.assertIn("Inside Period", html)
        self.assertNotIn("Just Before Period", html)
        self.assertNotIn("At Exclusive End", html)

    def test_no_new_conferences_skips_email_and_creates_no_ledger(self):
        self.add_user()
        self.add_conference(
            1,
            title="Older Conference",
            created_at=self.period.start_utc.replace(tzinfo=None)
            - timedelta(days=3),
            updated_at=self.period.start_utc.replace(tzinfo=None)
            + timedelta(days=1),
        )
        post = Mock(return_value=self.accepted_response())

        summary = self.run_worker(post)

        self.assertEqual(summary.new_conferences, 0)
        self.assertEqual(summary.users_without_new_conferences, 1)
        self.assertEqual(summary.digests_attempted, 0)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)
        post.assert_not_called()

    def test_opted_out_users_are_not_sent_email(self):
        self.add_user(enabled=False)
        self.add_conference(1)
        post = Mock(return_value=self.accepted_response())

        summary = self.run_worker(post)

        self.assertEqual(summary.opted_in_users, 0)
        self.assertEqual(summary.digests_sent, 0)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)
        post.assert_not_called()

    def test_repeated_execution_uses_one_stable_weekly_delivery_key(self):
        self.add_user()
        self.add_conference(1)
        post = Mock(return_value=self.accepted_response())

        first = self.run_worker(post)
        second = self.run_worker(post)

        self.assertEqual(first.digests_sent, 1)
        self.assertEqual(second.already_sent, 1)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 1)
        self.assertEqual(
            self.db.query(EmailDigestDelivery).one().logical_key,
            self.period.logical_key,
        )
        post.assert_called_once()

    def test_retry_uses_the_same_provider_idempotency_key(self):
        self.add_user()
        now = datetime.now(timezone.utc)
        self.update_sync_run(
            now - timedelta(minutes=5),
            now,
        )
        period = weekly_reporting_period(self.sync_run_id, now)
        self.add_conference(
            1,
            created_at=period.start_utc.replace(tzinfo=None) + timedelta(days=1),
        )
        post = Mock(
            side_effect=[
                self.rate_limited_response(),
                self.accepted_response("re_weekly_retry"),
            ]
        )

        first = self.run_worker(post)
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(first.retry_scheduled, 1)
        self.assertEqual(delivery.status, "failed")
        first_key = post.call_args_list[0].kwargs["headers"]["Idempotency-Key"]

        delivery.next_attempt_at = now - timedelta(seconds=1)
        self.db.commit()
        second = self.run_worker(post)

        self.assertEqual(second.digests_sent, 1)
        self.assertEqual(delivery.status, "sent")
        self.assertEqual(delivery.attempt_count, 2)
        self.assertEqual(
            post.call_args_list[1].kwargs["headers"]["Idempotency-Key"],
            first_key,
        )
        self.assertEqual(post.call_count, 2)

    def test_utc_period_and_naive_created_at_semantics_are_explicit(self):
        before_utc_midnight = datetime(
            2030,
            1,
            10,
            1,
            30,
            tzinfo=timezone(timedelta(hours=2)),
        )
        period = weekly_reporting_period(42, before_utc_midnight)

        self.assertEqual(
            period.end_utc,
            datetime(2030, 1, 9, 23, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            period.start_utc,
            datetime(2030, 1, 2, 23, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            period.logical_key,
            "weekly:sync:42",
        )
        self.assertEqual(period.end_utc - period.start_utc, timedelta(days=7))
        self.assertFalse(Conference.__table__.c.created_at.type.timezone)
        self.assertEqual(
            str(Conference.__table__.c.created_at.server_default.arg),
            "CURRENT_TIMESTAMP",
        )
        self.assertTrue(_is_utc_timezone("UTC"))
        self.assertTrue(_is_utc_timezone("Etc/UTC"))
        self.assertFalse(_is_utc_timezone("America/Los_Angeles"))
        with self.assertRaises(ValueError):
            weekly_reporting_period(42, datetime(2030, 1, 10, 0, 0))
        with self.assertRaises(ValueError):
            weekly_reporting_period(42, None)

    def test_sync_finish_timestamps_are_normalized_or_rejected_by_dialect(self):
        offset_timestamp = datetime(
            2030,
            1,
            10,
            14,
            0,
            tzinfo=timezone(timedelta(hours=2)),
        )
        self.assertEqual(
            _sync_finished_at_utc(offset_timestamp, "postgresql"),
            datetime(2030, 1, 10, 12, 0, tzinfo=timezone.utc),
        )
        with self.assertRaises(SuccessfulSyncRequiredError):
            _sync_finished_at_utc(datetime(2030, 1, 10, 12, 0), "postgresql")
        self.assertEqual(
            _sync_finished_at_utc(datetime(2030, 1, 10, 12, 0), "sqlite"),
            datetime(2030, 1, 10, 12, 0, tzinfo=timezone.utc),
        )

    def test_utc_defaults_change_future_values_without_rewriting_history(self):
        migrations = Path(__file__).resolve().parents[1] / "migrations"
        migration = (
            migrations / "009_utc_conference_timestamp_defaults.sql"
        ).read_text(encoding="utf-8")
        rollback = (
            migrations
            / "rollback"
            / "009_utc_conference_timestamp_defaults.sql"
        ).read_text(encoding="utf-8")
        schema = (migrations.parent / "schema.sql").read_text(encoding="utf-8")

        self.assertIn("timezone('UTC', CURRENT_TIMESTAMP)", migration)
        self.assertNotIn("UPDATE PUBLIC.CONFERENCES", migration.upper())
        self.assertIn("SET DEFAULT CURRENT_TIMESTAMP", rollback)
        self.assertIn("created_at TIMESTAMP WITHOUT TIME ZONE", schema)
        self.assertIn("DEFAULT (timezone('UTC', CURRENT_TIMESTAMP))", schema)

    def test_latest_ieee_sync_must_be_successful(self):
        self.db.execute(
            text(
                "INSERT INTO sync_runs "
                "(id, source, status, started_at, finished_at, "
                "github_run_id, github_run_attempt) "
                "VALUES (2, 'IEEE', 'failed', :started_at, :finished_at, 902, 1)"
            ),
            {
                "started_at": self.now + timedelta(minutes=1),
                "finished_at": self.now + timedelta(minutes=2),
            },
        )
        self.db.commit()
        post = Mock(return_value=self.accepted_response())

        with self.assertRaises(SuccessfulSyncRequiredError):
            self.run_worker(post)

        post.assert_not_called()
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

    def test_worker_rejects_missing_or_mismatched_sync_correlation(self):
        post = Mock(return_value=self.accepted_response())

        with self.assertRaises(SuccessfulSyncRequiredError):
            self.run_worker(
                post,
                expected_sync_workflow_run_id=self.sync_workflow_run_id + 1,
            )
        with self.assertRaises(SuccessfulSyncRequiredError):
            self.run_worker(post, expected_sync_workflow_run_id=None)

        post.assert_not_called()
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

    def test_worker_rejects_uncorrelated_newer_sync_run(self):
        self.db.execute(
            text(
                "UPDATE sync_runs SET github_run_id = NULL, "
                "github_run_attempt = NULL WHERE id = :id"
            ),
            {"id": self.sync_run_id},
        )
        self.db.commit()
        self.add_user()
        self.add_conference(1)
        post = Mock(return_value=self.accepted_response())

        with self.assertRaises(SuccessfulSyncRequiredError):
            self.run_worker(post)

        post.assert_not_called()
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

    def test_worker_rejects_cancelled_sync_after_success(self):
        self.db.execute(
            text(
                "INSERT INTO sync_runs "
                "(id, source, status, started_at, finished_at, "
                "github_run_id, github_run_attempt) "
                "VALUES (2, 'IEEE', 'cancelled', :started_at, :finished_at, 902, 1)"
            ),
            {
                "started_at": self.now - timedelta(minutes=2),
                "finished_at": self.now - timedelta(minutes=1),
            },
        )
        self.db.commit()
        self.add_user()
        self.add_conference(1)
        post = Mock(return_value=self.accepted_response())

        with self.assertRaises(SuccessfulSyncRequiredError):
            self.run_worker(post, expected_sync_workflow_run_id=902)

        post.assert_not_called()
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

    def test_worker_rejects_skipped_and_lock_contended_sync_attempts(self):
        self.add_user()
        self.add_conference(1)
        post = Mock(return_value=self.accepted_response())
        for run_id, status in ((2, "skipped"), (3, "lock_contended")):
            with self.subTest(status=status):
                started_at = self.now - timedelta(minutes=3 - run_id)
                self.db.execute(
                    text(
                        "INSERT INTO sync_runs "
                        "(id, source, status, started_at, finished_at, "
                        "github_run_id, github_run_attempt) "
                        "VALUES (:id, 'IEEE', :status, :started_at, "
                        ":finished_at, :github_run_id, 1)"
                    ),
                    {
                        "id": run_id,
                        "status": status,
                        "started_at": started_at,
                        "finished_at": started_at + timedelta(seconds=1),
                        "github_run_id": 900 + run_id,
                    },
                )
                self.db.commit()
                with self.assertRaises(SuccessfulSyncRequiredError):
                    self.run_worker(
                        post,
                        expected_sync_workflow_run_id=900 + run_id,
                    )

        post.assert_not_called()
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

    def test_worker_rejects_stale_database_sync(self):
        current_time = self.now
        stale_finished_at = current_time - timedelta(hours=72, seconds=1)
        self.update_sync_run(
            stale_finished_at - timedelta(minutes=4),
            stale_finished_at,
        )
        self.add_user()
        self.add_conference(1)
        post = Mock(return_value=self.accepted_response())

        with self.assertRaises(SuccessfulSyncRequiredError):
            self.run_worker(post, now=current_time)

        post.assert_not_called()
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

    def test_concurrent_worker_runs_claim_and_send_once(self):
        self.add_user()
        self.add_conference(1)
        self.db.close()
        post = Mock(return_value=self.accepted_response())
        barrier = threading.Barrier(2)

        def run_concurrently():
            with self.Session() as db:
                service = self.create_service(post, db=db)
                return process_weekly_new_conference_digests(
                    db,
                    email_service=_BarrierWeeklyEmailService(service, barrier),
                    app_url="https://confcal.example",
                    expected_sync_workflow_run_id=self.sync_workflow_run_id,
                    expected_sync_workflow_run_attempt=self.sync_workflow_run_attempt,
                    now=self.now + timedelta(seconds=1),
                )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            summaries = list(executor.map(lambda _: run_concurrently(), range(2)))

        self.db = self.Session()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 1)
        self.assertEqual(self.db.query(EmailDigestDelivery).one().status, "sent")
        self.assertEqual(sum(summary.digests_sent for summary in summaries), 1)
        self.assertEqual(
            sum(summary.in_progress + summary.already_sent for summary in summaries),
            1,
        )


if __name__ == "__main__":
    unittest.main()
