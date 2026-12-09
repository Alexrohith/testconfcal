import concurrent.futures
import tempfile
import threading
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.email_delivery import (
    RESEND_DAILY_DIGEST_LIMIT,
    RESEND_DAILY_EMAIL_LIMIT,
    RESEND_MONTHLY_EMAIL_LIMIT,
    finalize_resend_email_quota_reservation,
    reserve_resend_email_quota,
)
from app.models.conference import (
    EmailDigestDelivery,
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


if __name__ == "__main__":
    unittest.main()
