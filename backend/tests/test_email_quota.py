import concurrent.futures
import re
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.email_delivery import (
    GMAIL_SMTP_DIGEST_LIMIT,
    GMAIL_SMTP_ESSENTIAL_LIMIT,
    GMAIL_SMTP_MESSAGE_LIMIT,
    RESEND_DAILY_DIGEST_LIMIT,
    RESEND_DAILY_EMAIL_LIMIT,
    RESEND_MONTHLY_EMAIL_LIMIT,
    finalize_gmail_smtp_email_quota_reservation,
    finalize_resend_email_quota_reservation,
    reserve_gmail_smtp_email_quota,
    reserve_resend_email_quota,
)
from app.models.conference import (
    EmailDigestDelivery,
    EmailGmailQuotaLock,
    EmailGmailQuotaReservation,
    EmailResendQuotaReservation,
    EmailResendQuotaUsage,
    User,
)


class ResendEmailQuotaTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        database_path = Path(self.temporary_directory.name) / "email-quota.sqlite"
        self.engine = create_engine(
            f"sqlite:///{database_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        User.__table__.create(self.engine)
        EmailDigestDelivery.__table__.create(self.engine)
        EmailResendQuotaUsage.__table__.create(self.engine)
        EmailResendQuotaReservation.__table__.create(self.engine)
        self.user_id = uuid4()
        with self.engine.begin() as connection:
            connection.execute(
                text("INSERT INTO users (id, email) VALUES (:id, :email)"),
                {"id": self.user_id.hex, "email": "quota@example.test"},
            )
        self.db = self.Session()
        self.now = datetime(2030, 7, 9, 23, 59, tzinfo=timezone.utc)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.temporary_directory.cleanup()

    def _delivery(self, logical_key, **values):
        delivery = EmailDigestDelivery(
            user_id=self.user_id,
            stream_type="daily_deadline",
            logical_key=logical_key,
            **values,
        )
        self.db.add(delivery)
        self.db.commit()
        return delivery

    def _reserve(self, logical_key, priority="digest", now=None):
        delivery = self._delivery(logical_key)
        result = reserve_resend_email_quota(
            self.db,
            delivery.id,
            attempt_count=1,
            priority=priority,
            now=now or self.now,
        )
        return delivery, result

    def test_digest_target_reserves_fifteen_daily_slots_for_essential_mail(self):
        for index in range(RESEND_DAILY_DIGEST_LIMIT):
            _, result = self._reserve(f"digest-{index}")
            self.assertTrue(result.allowed)

        _, digest_denial = self._reserve("digest-over-target")
        self.assertFalse(digest_denial.allowed)
        self.assertEqual(
            digest_denial.error_code,
            "resend_daily_digest_target_reached",
        )
        self.assertEqual(
            digest_denial.retry_at,
            datetime(2030, 7, 10, tzinfo=timezone.utc),
        )

        for index in range(
            RESEND_DAILY_EMAIL_LIMIT - RESEND_DAILY_DIGEST_LIMIT
        ):
            _, result = self._reserve(f"essential-{index}", priority="essential")
            self.assertTrue(result.allowed)

        _, essential_denial = self._reserve(
            "essential-over-limit",
            priority="essential",
        )
        self.assertFalse(essential_denial.allowed)
        self.assertEqual(
            essential_denial.error_code,
            "resend_daily_quota_exhausted",
        )
        day_usage = self.db.get(
            EmailResendQuotaUsage,
            ("day", self.now.date()),
        )
        self.assertEqual(day_usage.used_count, RESEND_DAILY_EMAIL_LIMIT)
        self.assertEqual(day_usage.digest_count, RESEND_DAILY_DIGEST_LIMIT)

    def test_monthly_limit_defers_digests_and_essential_mail(self):
        month_start = self.now.date().replace(day=1)
        self.db.add(
            EmailResendQuotaUsage(
                period_type="month",
                period_start=month_start,
                used_count=RESEND_MONTHLY_EMAIL_LIMIT - 1,
                digest_count=RESEND_MONTHLY_EMAIL_LIMIT - 1,
            )
        )
        self.db.commit()

        _, allowed = self._reserve("monthly-last-slot", priority="essential")
        _, denied = self._reserve("monthly-over-limit", priority="digest")

        self.assertTrue(allowed.allowed)
        self.assertFalse(denied.allowed)
        self.assertEqual(
            denied.error_code,
            "resend_monthly_quota_exhausted",
        )
        self.assertEqual(
            denied.retry_at,
            datetime(2030, 8, 1, tzinfo=timezone.utc),
        )
        month_usage = self.db.get(
            EmailResendQuotaUsage,
            ("month", month_start),
        )
        self.assertEqual(month_usage.used_count, RESEND_MONTHLY_EMAIL_LIMIT)
        _, essential_denied = self._reserve(
            "monthly-essential-over-limit",
            priority="essential",
        )
        self.assertFalse(essential_denied.allowed)
        self.assertEqual(
            essential_denied.error_code,
            "resend_monthly_quota_exhausted",
        )

    def test_known_rejection_releases_daily_and_monthly_reservations(self):
        delivery, reserved = self._reserve("released")
        self.assertTrue(reserved.allowed)

        self.assertTrue(
            finalize_resend_email_quota_reservation(
                self.db,
                delivery.id,
                attempt_count=1,
                accepted=False,
                now=self.now,
            )
        )
        self.assertEqual(
            self.db.get(
                EmailResendQuotaUsage,
                ("day", self.now.date()),
            ).used_count,
            0,
        )
        self.assertEqual(
            self.db.get(
                EmailResendQuotaUsage,
                ("month", self.now.date().replace(day=1)),
            ).used_count,
            0,
        )
        reservation = self.db.query(EmailResendQuotaReservation).one()
        self.assertEqual(reservation.status, "released")

    def test_concurrent_digest_reservations_never_exceed_daily_target(self):
        delivery_ids = []
        for index in range(96):
            delivery = self._delivery(f"concurrent-{index}")
            delivery_ids.append(delivery.id)
        barrier = threading.Barrier(12)

        def reserve(delivery_id):
            with self.Session() as db:
                barrier.wait(timeout=20)
                return reserve_resend_email_quota(
                    db,
                    delivery_id,
                    attempt_count=1,
                    priority="digest",
                    now=self.now,
                ).allowed

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
            results = list(executor.map(reserve, delivery_ids))

        self.assertEqual(sum(results), RESEND_DAILY_DIGEST_LIMIT)
        day_usage = self.db.get(
            EmailResendQuotaUsage,
            ("day", self.now.date()),
        )
        self.assertEqual(day_usage.used_count, RESEND_DAILY_DIGEST_LIMIT)
        self.assertEqual(day_usage.digest_count, RESEND_DAILY_DIGEST_LIMIT)

    def test_concurrent_retries_never_exceed_remaining_daily_digest_quota(self):
        self.db.add(
            EmailResendQuotaUsage(
                period_type="day",
                period_start=self.now.date(),
                used_count=RESEND_DAILY_DIGEST_LIMIT - 5,
                digest_count=RESEND_DAILY_DIGEST_LIMIT - 5,
            )
        )
        self.db.commit()
        delivery_ids = [
            self._delivery(
                f"concurrent-retry-{index}",
                status="failed",
                attempt_count=1,
                next_attempt_at=self.now,
            ).id
            for index in range(96)
        ]
        barrier = threading.Barrier(12)

        def reserve_retry(delivery_id):
            with self.Session() as db:
                barrier.wait(timeout=20)
                return reserve_resend_email_quota(
                    db,
                    delivery_id,
                    attempt_count=2,
                    priority="digest",
                    now=self.now,
                ).allowed

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
            results = list(executor.map(reserve_retry, delivery_ids))

        self.assertEqual(sum(results), 5)
        day_usage = self.db.get(
            EmailResendQuotaUsage,
            ("day", self.now.date()),
        )
        self.assertEqual(
            day_usage.used_count,
            RESEND_DAILY_DIGEST_LIMIT,
        )
        self.assertEqual(
            day_usage.digest_count,
            RESEND_DAILY_DIGEST_LIMIT,
        )
        self.assertEqual(
            self.db.query(EmailResendQuotaReservation)
            .filter_by(attempt_count=2, status="reserved")
            .count(),
            5,
        )

    def test_concurrent_retries_reuse_an_already_consumed_slot(self):
        delivery, initial_reservation = self._reserve("concurrent-uncertain-retry")
        self.assertTrue(initial_reservation.allowed)
        self.assertTrue(
            finalize_resend_email_quota_reservation(
                self.db,
                delivery.id,
                attempt_count=1,
                accepted=True,
                now=self.now,
            )
        )
        barrier = threading.Barrier(12)

        def reserve_retry():
            with self.Session() as db:
                barrier.wait(timeout=20)
                return reserve_resend_email_quota(
                    db,
                    delivery.id,
                    attempt_count=2,
                    priority="digest",
                    now=self.now,
                )

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
            futures = [executor.submit(reserve_retry) for _ in range(12)]
            results = [future.result() for future in futures]

        self.assertTrue(all(result.allowed for result in results))
        self.assertTrue(
            all(result.reservation_attempt_count == 1 for result in results)
        )
        self.assertTrue(
            all(result.reservation_status == "consumed" for result in results)
        )
        day_usage = self.db.get(
            EmailResendQuotaUsage,
            ("day", self.now.date()),
        )
        self.db.refresh(day_usage)
        self.assertEqual(
            day_usage.used_count,
            1,
        )
        self.assertEqual(
            self.db.query(EmailResendQuotaReservation).count(),
            1,
        )

    def test_quota_migration_has_a_rollback_companion(self):
        migrations = Path(__file__).resolve().parents[1] / "migrations"
        migration = (
            migrations / "011_resend_email_quota.sql"
        ).read_text(encoding="utf-8")
        rollback = (
            migrations / "rollback" / "011_resend_email_quota.sql"
        ).read_text(encoding="utf-8")

        self.assertIn("CREATE TABLE public.email_resend_quota_usage", migration)
        self.assertIn(
            "CREATE TABLE public.email_resend_quota_reservations",
            migration,
        )
        self.assertIn("'transactional'", migration)
        self.assertIn(
            "UNIQUE (delivery_id, attempt_count)",
            migration,
        )
        self.assertIn(
            "DROP TABLE IF EXISTS public.email_resend_quota_reservations",
            rollback,
        )
        self.assertIn(
            "DROP TABLE IF EXISTS public.email_resend_quota_usage",
            rollback,
        )


class GmailSMTPEmailQuotaTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        database_path = Path(self.temporary_directory.name) / "gmail-email-quota.sqlite"
        self.engine = create_engine(
            f"sqlite:///{database_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        User.__table__.create(self.engine)
        EmailDigestDelivery.__table__.create(self.engine)
        EmailGmailQuotaLock.__table__.create(self.engine)
        EmailGmailQuotaReservation.__table__.create(self.engine)
        self.user_id = uuid4()
        with self.engine.begin() as connection:
            connection.execute(
                text("INSERT INTO users (id, email) VALUES (:id, :email)"),
                {"id": self.user_id.hex, "email": "gmail-quota@example.test"},
            )
        self.db = self.Session()
        self.now = datetime(2030, 7, 9, 23, 59, tzinfo=timezone.utc)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.temporary_directory.cleanup()

    def _delivery(self, logical_key):
        delivery = EmailDigestDelivery(
            user_id=self.user_id,
            stream_type="daily_deadline",
            logical_key=logical_key,
        )
        self.db.add(delivery)
        self.db.commit()
        return delivery

    def _reserve(
        self,
        logical_key,
        priority="digest",
        now=None,
        attempt_count=1,
    ):
        delivery = self._delivery(logical_key)
        result = reserve_gmail_smtp_email_quota(
            self.db,
            delivery.id,
            attempt_count=attempt_count,
            priority=priority,
            now=now or self.now,
        )
        return delivery, result

    def test_digest_limit_preserves_essential_slots_and_shared_total(self):
        for index in range(GMAIL_SMTP_DIGEST_LIMIT):
            _, result = self._reserve(f"digest-{index}")
            self.assertTrue(result.allowed)

        _, digest_denial = self._reserve("digest-over-limit")
        self.assertFalse(digest_denial.allowed)
        self.assertEqual(
            digest_denial.error_code,
            "gmail_smtp_rolling_24h_digest_limit",
        )
        self.assertEqual(digest_denial.retry_at, self.now + timedelta(hours=24))

        for index in range(GMAIL_SMTP_ESSENTIAL_LIMIT):
            _, result = self._reserve(
                f"essential-{index}",
                priority="essential",
            )
            self.assertTrue(result.allowed)

        _, total_denial = self._reserve(
            "total-over-limit",
            priority="essential",
        )
        self.assertFalse(total_denial.allowed)
        self.assertEqual(
            total_denial.error_code,
            "gmail_smtp_rolling_24h_total_limit",
        )
        self.assertEqual(
            self.db.query(EmailGmailQuotaReservation)
            .filter(EmailGmailQuotaReservation.status.in_(("reserved", "consumed")))
            .count(),
            GMAIL_SMTP_MESSAGE_LIMIT,
        )

    def test_essential_messages_have_a_twenty_message_limit(self):
        for index in range(GMAIL_SMTP_ESSENTIAL_LIMIT):
            _, result = self._reserve(
                f"essential-{index}",
                priority="essential",
            )
            self.assertTrue(result.allowed)

        _, denied = self._reserve(
            "essential-over-limit",
            priority="essential",
        )
        self.assertFalse(denied.allowed)
        self.assertEqual(
            denied.error_code,
            "gmail_smtp_rolling_24h_essential_limit",
        )

    def test_rolling_window_crosses_midnight_and_expires_at_exactly_24_hours(self):
        for index in range(GMAIL_SMTP_DIGEST_LIMIT):
            self._reserve(f"digest-{index}")
        for index in range(GMAIL_SMTP_ESSENTIAL_LIMIT):
            self._reserve(f"essential-{index}", priority="essential")

        after_midnight = datetime(2030, 7, 10, 0, 1, tzinfo=timezone.utc)
        _, still_limited = self._reserve(
            "still-in-window",
            priority="essential",
            now=after_midnight,
        )
        self.assertFalse(still_limited.allowed)
        self.assertEqual(
            still_limited.retry_at,
            datetime(2030, 7, 10, 23, 59, tzinfo=timezone.utc),
        )

        exact_expiry = self.now + timedelta(hours=24)
        _, expired = self._reserve(
            "window-expired",
            priority="essential",
            now=exact_expiry,
        )
        self.assertTrue(expired.allowed)

    def test_concurrent_reservations_obey_total_and_priority_limits(self):
        work = []
        for index in range(100):
            work.append((f"concurrent-digest-{index}", "digest"))
            work.append((f"concurrent-essential-{index}", "essential"))
        deliveries = [
            (self._delivery(logical_key).id, priority)
            for logical_key, priority in work
        ]
        barrier = threading.Barrier(20)

        def reserve(item):
            delivery_id, priority = item
            with self.Session() as db:
                barrier.wait(timeout=20)
                return reserve_gmail_smtp_email_quota(
                    db,
                    delivery_id,
                    attempt_count=1,
                    priority=priority,
                    now=self.now,
                )

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as executor:
            results = list(executor.map(reserve, deliveries))

        self.assertEqual(sum(result.allowed for result in results), 100)
        active = (
            self.db.query(EmailGmailQuotaReservation)
            .filter(EmailGmailQuotaReservation.status.in_(("reserved", "consumed")))
            .all()
        )
        self.assertEqual(len(active), GMAIL_SMTP_MESSAGE_LIMIT)
        self.assertEqual(
            sum(item.priority == "digest" for item in active),
            GMAIL_SMTP_DIGEST_LIMIT,
        )
        self.assertEqual(
            sum(item.priority == "essential" for item in active),
            GMAIL_SMTP_ESSENTIAL_LIMIT,
        )

    def test_uncertain_retry_reuses_consumed_reservation(self):
        delivery, initial = self._reserve("uncertain-retry")
        self.assertTrue(initial.reservation_is_new)
        self.assertTrue(
            finalize_gmail_smtp_email_quota_reservation(
                self.db,
                delivery.id,
                initial.reservation_attempt_count,
                accepted=True,
                now=self.now,
            )
        )

        retry = reserve_gmail_smtp_email_quota(
            self.db,
            delivery.id,
            attempt_count=2,
            priority="digest",
            now=self.now + timedelta(minutes=5),
        )
        self.assertTrue(retry.allowed)
        self.assertFalse(retry.reservation_is_new)
        self.assertEqual(retry.reservation_attempt_count, 1)
        self.assertEqual(retry.reservation_status, "consumed")
        self.assertEqual(
            self.db.query(EmailGmailQuotaReservation).count(),
            1,
        )

    def test_crash_recovery_reuses_reservation_and_known_rejection_releases_it(self):
        delivery, initial = self._reserve("crash-recovery")
        recovered = reserve_gmail_smtp_email_quota(
            self.db,
            delivery.id,
            attempt_count=2,
            priority="digest",
            now=self.now + timedelta(minutes=1),
        )
        self.assertTrue(recovered.allowed)
        self.assertFalse(recovered.reservation_is_new)
        self.assertEqual(recovered.reservation_attempt_count, 1)
        self.assertEqual(
            self.db.query(EmailGmailQuotaReservation).count(),
            1,
        )

        self.assertTrue(
            finalize_gmail_smtp_email_quota_reservation(
                self.db,
                delivery.id,
                initial.reservation_attempt_count,
                accepted=False,
                now=self.now + timedelta(minutes=1),
            )
        )
        new_attempt = reserve_gmail_smtp_email_quota(
            self.db,
            delivery.id,
            attempt_count=3,
            priority="digest",
            now=self.now + timedelta(minutes=2),
        )
        self.assertTrue(new_attempt.allowed)
        self.assertTrue(new_attempt.reservation_is_new)
        self.assertEqual(
            self.db.query(EmailGmailQuotaReservation)
            .filter(EmailGmailQuotaReservation.status.in_(("reserved", "consumed")))
            .count(),
            1,
        )

    def test_expired_reservation_is_reused_and_recharged_in_current_window(self):
        delivery, initial = self._reserve("expired-reservation")
        expired_at = self.now + timedelta(hours=25)
        renewed = reserve_gmail_smtp_email_quota(
            self.db,
            delivery.id,
            attempt_count=2,
            priority="digest",
            now=expired_at,
        )

        self.assertTrue(renewed.allowed)
        self.assertTrue(renewed.reservation_is_new)
        self.assertEqual(renewed.reservation_attempt_count, 1)
        reservation = self.db.query(EmailGmailQuotaReservation).one()
        self.assertEqual(reservation.delivery_id, delivery.id)
        self.assertEqual(reservation.attempt_count, initial.reservation_attempt_count)
        self.assertEqual(reservation.created_at.replace(tzinfo=timezone.utc), expired_at)
        self.assertEqual(
            self.db.query(EmailGmailQuotaReservation)
            .filter(EmailGmailQuotaReservation.status.in_(("reserved", "consumed")))
            .count(),
            1,
        )

    def test_gmail_quota_migration_and_schema_have_no_monthly_bucket(self):
        migrations = Path(__file__).resolve().parents[1] / "migrations"
        migration = (
            migrations / "012_gmail_smtp_rolling_quota.sql"
        ).read_text(encoding="utf-8")
        rollback = (
            migrations / "rollback" / "012_gmail_smtp_rolling_quota.sql"
        ).read_text(encoding="utf-8")
        schema = (migrations.parent / "schema.sql").read_text(encoding="utf-8")

        self.assertIn("email_gmail_quota_locks", migration)
        self.assertIn("email_gmail_quota_reservations", migration)
        self.assertIn("UNIQUE (delivery_id, attempt_count)", migration)
        self.assertNotIn("period_month", migration)
        self.assertIn(
            "DROP TABLE IF EXISTS public.email_gmail_quota_reservations",
            rollback,
        )
        self.assertNotIn(
            "email_gmail_quota_usage",
            schema,
        )
        self.assertIn(
            "INSERT INTO public.email_gmail_quota_locks (id) VALUES (1)",
            migration,
        )
        self.assertIn(
            "INSERT INTO email_gmail_quota_locks (id) VALUES (1)",
            schema,
        )

        for sql in (migration, schema):
            for model in (EmailGmailQuotaLock, EmailGmailQuotaReservation):
                table_match = re.search(
                    rf"CREATE TABLE (?:public\.)?{re.escape(model.__tablename__)}"
                    rf"\s*\((.*?)\n\);",
                    sql,
                    re.DOTALL,
                )
                self.assertIsNotNone(table_match, model.__tablename__)
                definition = table_match.group(1)
                for column in model.__table__.columns:
                    self.assertRegex(
                        definition,
                        rf"(?m)^\s*{re.escape(column.name)}\s",
                    )
                for constraint in model.__table__.constraints:
                    if constraint.name:
                        self.assertIn(constraint.name, definition)

        self.assertIn(
            "ix_email_gmail_quota_reservations_status_created",
            migration,
        )
        self.assertIn(
            "ix_email_gmail_quota_reservations_status_created",
            schema,
        )


if __name__ == "__main__":
    unittest.main()
