import concurrent.futures
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from cryptography.fernet import Fernet
from sqlalchemy import Column, Integer, Table, Uuid, create_engine, text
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
from scripts.send_daily_deadline_digests import (
    DailyDeadlineDigestSummary,
    process_daily_deadline_digests,
    utc_calendar_date,
)
from scripts import send_daily_deadline_digests as daily_digest_worker


class _BarrierEmailService:
    def __init__(self, service, barrier):
        self._service = service
        self._barrier = barrier

    def send_daily_deadline_digest(self, *args, **kwargs):
        self._barrier.wait(timeout=10)
        return self._service.send_daily_deadline_digest(*args, **kwargs)


class DailyDeadlineDigestWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        database_path = (
            Path(self.temporary_directory.name) / "daily-digest-tests.sqlite"
        )
        self.engine = create_engine(
            URL.create("sqlite", database=str(database_path)),
            connect_args={"check_same_thread": False, "timeout": 15},
        )
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

        saved_conferences_table = Table(
            "saved_conferences",
            Base.metadata,
            Column("user_id", Uuid(as_uuid=True), primary_key=True),
            Column("conference_id", Integer, primary_key=True),
            extend_existing=True,
        )
        User.__table__.create(self.engine)
        saved_conferences_table.create(self.engine)
        Conference.__table__.create(self.engine)
        UserEmailPreference.__table__.create(self.engine)
        EmailDigestDelivery.__table__.create(self.engine)
        EmailResendQuotaUsage.__table__.create(self.engine)
        EmailResendQuotaReservation.__table__.create(self.engine)
        EmailUnsubscribeToken.__table__.create(self.engine)

        self.db = self.Session()
        self.processing_date = date(2030, 1, 10)
        self.retry_encryption_key = Fernet.generate_key().decode("ascii")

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
                daily_deadline_digest_enabled=enabled,
                weekly_new_conference_digest_enabled=False,
            )
        )
        self.db.commit()
        return user_id

    def add_conference(self, conference_id, deadline, title=None, website=None):
        self.db.add(
            Conference(
                id=conference_id,
                source="IEEE",
                event_id=conference_id + 1000,
                title=title or f"Conference {conference_id}",
                start_date=self.processing_date + timedelta(days=40),
                end_date=self.processing_date + timedelta(days=41),
                paper_deadline=deadline,
                website=website,
            )
        )
        self.db.commit()

    def save_conference(self, user_id, conference_id):
        self.db.execute(
            text(
                "INSERT INTO saved_conferences (user_id, conference_id) "
                "VALUES (:user_id, :conference_id)"
            ),
            {"user_id": user_id.hex, "conference_id": conference_id},
        )
        self.db.commit()

    @staticmethod
    def accepted_response(message_id="re_daily_digest_123"):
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
        service = self.create_service(post, **service_options)
        return process_daily_deadline_digests(
            self.db,
            processing_date=kwargs.pop("processing_date", self.processing_date),
            email_service=service,
            app_url="https://confcal.example",
            **kwargs,
        )

    def test_exact_7_3_1_day_milestones_include_only_saved_conferences(self):
        user_id = self.add_user()
        saved_titles = []
        for conference_id, days_before in enumerate((1, 3, 7), start=1):
            title = f"Saved Conference {days_before}"
            saved_titles.append(title)
            self.add_conference(
                conference_id,
                self.processing_date + timedelta(days=days_before),
                title=title,
            )
            self.save_conference(user_id, conference_id)

        self.add_conference(
            4,
            self.processing_date + timedelta(days=1),
            title="Unsaved Conference",
        )

        post = Mock(return_value=self.accepted_response())
        summary = self.run_worker(post)

        self.assertEqual(summary.opted_in_users, 1)
        self.assertEqual(summary.users_with_qualifying_conferences, 1)
        self.assertEqual(summary.digests_sent, 1)
        self.assertEqual(summary.digests_attempted, 1)
        post.assert_called_once()
        html = post.call_args.kwargs["json"]["html"]
        plain_text = post.call_args.kwargs["json"]["text"]
        for title in saved_titles:
            self.assertIn(title, html)
            self.assertIn(title, plain_text)
        self.assertNotIn("Unsaved Conference", html)
        self.assertNotIn("Unsaved Conference", plain_text)
        for days_before in (1, 3, 7):
            self.assertIn(f"{days_before} day", html)

    def test_disabled_preferences_are_never_sent(self):
        user_id = self.add_user(enabled=False)
        self.add_conference(
            1,
            self.processing_date + timedelta(days=1),
            title="Opted-out Conference",
        )
        self.save_conference(user_id, 1)
        post = Mock(return_value=self.accepted_response())

        summary = self.run_worker(post)

        self.assertEqual(summary.opted_in_users, 0)
        self.assertEqual(summary.digests_attempted, 0)
        self.assertEqual(summary.digests_sent, 0)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)
        post.assert_not_called()

    def test_preference_disabled_during_run_is_rechecked_before_send(self):
        first_user_id, second_user_id = sorted((uuid4(), uuid4()))
        first_user_id = self.add_user(user_id=first_user_id, name="First")
        second_user_id = self.add_user(
            user_id=second_user_id,
            email="second@example.test",
            name="Second",
        )
        for conference_id, user_id in ((1, first_user_id), (2, second_user_id)):
            self.add_conference(
                conference_id,
                self.processing_date + timedelta(days=1),
            )
            self.save_conference(user_id, conference_id)

        post = Mock(return_value=self.accepted_response())
        service = self.create_service(post)
        test_case = self

        class OptsOutSecondUser:
            def send_daily_deadline_digest(self, user_id, *args, **kwargs):
                if user_id == first_user_id:
                    preference = (
                        test_case.db.query(UserEmailPreference)
                        .filter_by(user_id=second_user_id)
                        .one()
                    )
                    preference.daily_deadline_digest_enabled = False
                    test_case.db.commit()
                return service.send_daily_deadline_digest(
                    user_id,
                    *args,
                    **kwargs,
                )

        summary = process_daily_deadline_digests(
            self.db,
            processing_date=self.processing_date,
            email_service=OptsOutSecondUser(),
            app_url="https://confcal.example",
        )

        self.assertEqual(summary.opted_in_users, 2)
        self.assertEqual(summary.digests_sent, 1)
        self.assertEqual(summary.users_disabled_before_send, 1)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 1)
        post.assert_called_once()

    def test_user_without_qualifying_saved_deadlines_is_skipped(self):
        user_id = self.add_user()
        self.add_conference(1, None, title="No Deadline")
        self.save_conference(user_id, 1)
        self.add_conference(
            2,
            self.processing_date + timedelta(days=2),
            title="Not At A Milestone",
        )
        self.save_conference(user_id, 2)
        self.add_conference(
            3,
            self.processing_date + timedelta(days=8),
            title="Outside Milestone Window",
        )
        self.save_conference(user_id, 3)
        post = Mock(return_value=self.accepted_response())

        summary = self.run_worker(post)

        self.assertEqual(summary.opted_in_users, 1)
        self.assertEqual(summary.users_without_qualifying_conferences, 1)
        self.assertEqual(summary.digests_attempted, 0)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)
        post.assert_not_called()

    def test_multiple_conferences_are_combined_into_one_personalized_digest(self):
        user_id = self.add_user(name="Jordan")
        for conference_id, days_before in ((1, 1), (2, 1), (3, 3)):
            self.add_conference(
                conference_id,
                self.processing_date + timedelta(days=days_before),
                title=f"Jordan's Conference {conference_id}",
            )
            self.save_conference(user_id, conference_id)
        post = Mock(return_value=self.accepted_response())

        summary = self.run_worker(post)

        self.assertEqual(summary.digests_sent, 1)
        post.assert_called_once()
        self.assertIn("Jordan", post.call_args.kwargs["json"]["html"])
        for conference_id in (1, 2, 3):
            self.assertIn(
                f"Jordan&#x27;s Conference {conference_id}",
                post.call_args.kwargs["json"]["html"],
            )
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 1)

    def test_same_saved_conference_is_delivered_personally_to_each_opted_in_user(self):
        first_user_id = self.add_user(
            email="ari@example.test",
            name="Ari",
        )
        second_user_id = self.add_user(
            email="Sam@example.test",
            name="Sam",
        )
        self.add_conference(
            1,
            self.processing_date + timedelta(days=3),
            title="Shared Deadline Conference",
        )
        self.save_conference(first_user_id, 1)
        self.save_conference(second_user_id, 1)
        post = Mock(
            side_effect=[
                self.accepted_response("re_user_one"),
                self.accepted_response("re_user_two"),
            ]
        )

        summary = self.run_worker(post)

        self.assertEqual(summary.digests_sent, 2)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 2)
        recipients = {
            call.kwargs["json"]["to"][0]: call.kwargs["json"]["html"]
            for call in post.call_args_list
        }
        self.assertIn("Ari", recipients["ari@example.test"])
        self.assertIn("Sam", recipients["Sam@example.test"])
        self.assertTrue(
            all("Shared Deadline Conference" in html for html in recipients.values())
        )

    def test_repeated_daily_execution_uses_one_ledger_delivery(self):
        user_id = self.add_user()
        self.add_conference(1, self.processing_date + timedelta(days=7))
        self.save_conference(user_id, 1)
        post = Mock(return_value=self.accepted_response())

        first = self.run_worker(post)
        second = self.run_worker(post)

        self.assertEqual(first.digests_sent, 1)
        self.assertEqual(second.already_sent, 1)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 1)
        post.assert_called_once()

    def test_provider_failure_can_retry_same_logical_digest(self):
        user_id = self.add_user()
        self.add_conference(1, self.processing_date + timedelta(days=3))
        self.save_conference(user_id, 1)
        post = Mock(
            side_effect=[
                self.rate_limited_response(),
                self.accepted_response("re_daily_digest_retry"),
            ]
        )
        now = datetime.now(timezone.utc)

        first = self.run_worker(post, now=now)
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(first.retry_scheduled, 1)
        self.assertEqual(delivery.status, "failed")
        self.assertIsNotNone(delivery.next_attempt_at)
        first_key = post.call_args_list[0].kwargs["headers"]["Idempotency-Key"]

        delivery.next_attempt_at = now - timedelta(seconds=1)
        self.db.commit()
        second = self.run_worker(post, now=now + timedelta(minutes=1))

        self.assertEqual(second.digests_sent, 1)
        self.assertEqual(delivery.status, "sent")
        self.assertEqual(delivery.attempt_count, 2)
        self.assertEqual(
            post.call_args_list[1].kwargs["headers"]["Idempotency-Key"],
            first_key,
        )
        self.assertEqual(post.call_count, 2)

    def test_utc_date_boundaries_are_timezone_aware_and_deterministic(self):
        local_time_before_utc_midnight = datetime(
            2030,
            1,
            1,
            1,
            30,
            tzinfo=timezone(timedelta(hours=2)),
        )
        local_time_after_utc_midnight = datetime(
            2030,
            1,
            1,
            1,
            30,
            tzinfo=timezone(timedelta(hours=-5)),
        )

        self.assertEqual(
            utc_calendar_date(local_time_before_utc_midnight),
            date(2029, 12, 31),
        )
        self.assertEqual(
            utc_calendar_date(local_time_after_utc_midnight),
            date(2030, 1, 1),
        )
        with self.assertRaises(ValueError):
            utc_calendar_date(datetime(2030, 1, 1, 0, 0))
        with self.assertRaises(ValueError):
            process_daily_deadline_digests(
                self.db,
                processing_date=datetime(2030, 1, 1, tzinfo=timezone.utc),
                email_service=Mock(),
            )

    def test_deadline_milestones_use_the_utc_calendar_date(self):
        user_id = self.add_user()
        self.add_conference(1, date(2030, 1, 8))
        self.save_conference(user_id, 1)
        now = datetime(2030, 1, 1, 23, 45, tzinfo=timezone.utc)
        post = Mock(return_value=self.accepted_response())

        summary = self.run_worker(
            post,
            processing_date=None,
            now=now,
        )

        self.assertEqual(summary.processing_date, date(2030, 1, 1))
        self.assertEqual(summary.digests_sent, 1)
        self.assertIn("7 days", post.call_args.kwargs["json"]["html"])

    def test_main_uses_one_utc_instant_for_date_and_delivery(self):
        now = datetime(2030, 1, 1, 23, 59, tzinfo=timezone.utc)
        summary = DailyDeadlineDigestSummary(processing_date=date(2030, 1, 1))
        session_context = MagicMock()
        session_context.__enter__.return_value = self.db
        with (
            patch.object(daily_digest_worker, "datetime") as clock,
            patch.object(
                daily_digest_worker,
                "SessionLocal",
                return_value=session_context,
            ),
            patch.object(
                daily_digest_worker,
                "process_daily_deadline_digests",
                return_value=summary,
            ) as process,
            patch.object(daily_digest_worker, "_print_summary"),
        ):
            clock.now.return_value = now

            self.assertEqual(daily_digest_worker.main(), 0)

        self.assertEqual(
            process.call_args.kwargs["processing_date"],
            date(2030, 1, 1),
        )
        self.assertEqual(process.call_args.kwargs["now"], now)

    def test_concurrent_worker_runs_claim_and_send_once(self):
        user_id = self.add_user()
        self.add_conference(1, self.processing_date + timedelta(days=1))
        self.save_conference(user_id, 1)
        self.db.close()
        post = Mock(return_value=self.accepted_response())
        barrier = threading.Barrier(2)

        def run_concurrently():
            with self.Session() as db:
                service = self.create_service(post, db=db)
                return process_daily_deadline_digests(
                    db,
                    processing_date=self.processing_date,
                    email_service=_BarrierEmailService(service, barrier),
                    app_url="https://confcal.example",
                )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            summaries = list(executor.map(lambda _: run_concurrently(), range(2)))

        self.db = self.Session()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 1)
        self.assertEqual(
            self.db.query(EmailDigestDelivery).one().status,
            "sent",
        )
        self.assertEqual(
            sum(summary.digests_sent for summary in summaries),
            1,
        )
        self.assertEqual(
            sum(summary.in_progress + summary.already_sent for summary in summaries),
            1,
        )


if __name__ == "__main__":
    unittest.main()
