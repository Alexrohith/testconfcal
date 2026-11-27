import concurrent.futures
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

from app.email_delivery import (
    claim_email_delivery,
    create_or_get_email_delivery,
    get_or_create_email_preferences,
    mark_email_delivery_failed,
    mark_email_delivery_sent,
    update_email_preferences,
)
from app.models.conference import (
    Conference,
    EmailDigestDelivery,
    User,
    UserEmailPreference,
)


class EmailDeliveryInfrastructureTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        database_path = Path(self.temporary_directory.name) / "email-delivery-tests.sqlite"
        self.engine = create_engine(
            URL.create("sqlite", database=str(database_path)),
            connect_args={"check_same_thread": False, "timeout": 10},
        )
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        User.__table__.create(self.engine)
        Conference.__table__.create(self.engine)
        UserEmailPreference.__table__.create(self.engine)
        EmailDigestDelivery.__table__.create(self.engine)

        self.user_id = uuid4()
        self.other_user_id = uuid4()
        with self.engine.begin() as connection:
            connection.execute(
                text("INSERT INTO users (id, email) VALUES (:id, :email)"),
                [
                    {"id": self.user_id.hex, "email": "user@example.test"},
                    {"id": self.other_user_id.hex, "email": "other@example.test"},
                ],
            )

    def tearDown(self):
        self.engine.dispose()
        self.temporary_directory.cleanup()

    def test_preference_database_defaults_are_false(self):
        with self.engine.begin() as connection:
            connection.execute(
                text("INSERT INTO user_email_preferences (user_id) VALUES (:user_id)"),
                {"user_id": self.user_id.hex},
            )

        with self.Session() as db:
            preference = db.get(UserEmailPreference, self.user_id)
            self.assertFalse(preference.daily_deadline_digest_enabled)
            self.assertFalse(preference.weekly_new_conference_digest_enabled)

    def test_migration_backfills_existing_users_and_seeds_future_users(self):
        migration_path = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "004_email_digest_infrastructure.sql"
        )
        migration = migration_path.read_text(encoding="utf-8")

        self.assertIn(
            "INSERT INTO public.user_email_preferences (user_id)\nSELECT id\nFROM public.users",
            migration,
        )
        self.assertIn(
            "CREATE TRIGGER users_seed_email_preferences\nAFTER INSERT ON public.users",
            migration,
        )
        self.assertIn("daily_deadline_digest_enabled BOOLEAN NOT NULL DEFAULT FALSE", migration)
        self.assertIn("weekly_new_conference_digest_enabled BOOLEAN NOT NULL DEFAULT FALSE", migration)

    def test_preferences_are_scoped_to_each_user_and_update_independently(self):
        with self.Session() as db:
            first = get_or_create_email_preferences(db, self.user_id)
            second = get_or_create_email_preferences(db, self.other_user_id)
            self.assertFalse(first.daily_deadline_digest_enabled)
            self.assertFalse(first.weekly_new_conference_digest_enabled)
            self.assertFalse(second.daily_deadline_digest_enabled)
            self.assertFalse(second.weekly_new_conference_digest_enabled)

            updated = update_email_preferences(
                db,
                self.user_id,
                daily_deadline_digest_enabled=True,
                weekly_new_conference_digest_enabled=False,
            )
            other = db.query(UserEmailPreference).filter_by(user_id=self.other_user_id).one()

            self.assertTrue(updated.daily_deadline_digest_enabled)
            self.assertFalse(updated.weekly_new_conference_digest_enabled)
            self.assertFalse(other.daily_deadline_digest_enabled)
            self.assertFalse(other.weekly_new_conference_digest_enabled)

    def test_delivery_logical_key_is_unique_per_user_and_stream(self):
        with self.Session() as db:
            first = create_or_get_email_delivery(
                db,
                self.user_id,
                "daily_deadline",
                "2026-11-20",
            )
            duplicate = create_or_get_email_delivery(
                db,
                self.user_id,
                "daily_deadline",
                "2026-11-20",
            )
            other_stream = create_or_get_email_delivery(
                db,
                self.user_id,
                "weekly_new_conference",
                "2026-11-20",
            )
            other_user = create_or_get_email_delivery(
                db,
                self.other_user_id,
                "daily_deadline",
                "2026-11-20",
            )

            self.assertEqual(first.id, duplicate.id)
            self.assertNotEqual(first.id, other_stream.id)
            self.assertNotEqual(first.id, other_user.id)
            self.assertEqual(db.query(EmailDigestDelivery).count(), 3)

    def test_concurrent_claims_allow_only_one_worker(self):
        with self.Session() as db:
            delivery = create_or_get_email_delivery(
                db,
                self.user_id,
                "daily_deadline",
                "concurrent-claim",
            )
            delivery_id = delivery.id

        barrier = threading.Barrier(2)
        claim_time = datetime(2030, 1, 1, tzinfo=timezone.utc)

        def claim():
            with self.Session() as db:
                barrier.wait()
                return claim_email_delivery(db, delivery_id, now=claim_time)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            claims = list(executor.map(lambda _: claim(), range(2)))

        self.assertEqual(sum(result is not None for result in claims), 1)
        with self.Session() as db:
            delivery = db.get(EmailDigestDelivery, delivery_id)
            self.assertEqual(delivery.status, "processing")
            self.assertEqual(delivery.attempt_count, 1)

    def test_retry_waits_until_eligible_and_stale_claim_cannot_transition(self):
        initial_time = datetime(2030, 1, 1, tzinfo=timezone.utc)
        retry_time = initial_time + timedelta(minutes=10)
        with self.Session() as db:
            delivery = create_or_get_email_delivery(
                db,
                self.user_id,
                "weekly_new_conference",
                "retry-test",
            )
            first_claim = claim_email_delivery(db, delivery.id, now=initial_time)
            self.assertIsNotNone(first_claim)
            self.assertTrue(mark_email_delivery_failed(
                db,
                first_claim,
                error_code="provider_timeout",
                error_category="transient",
                retry_at=retry_time,
                now=initial_time,
            ))
            self.assertIsNone(claim_email_delivery(
                db,
                delivery.id,
                now=retry_time - timedelta(seconds=1),
            ))

            second_claim = claim_email_delivery(db, delivery.id, now=retry_time)
            self.assertIsNotNone(second_claim)
            self.assertEqual(second_claim.attempt_count, 2)
            self.assertFalse(mark_email_delivery_sent(
                db,
                first_claim,
                provider_message_id="stale-message",
                now=retry_time,
            ))
            self.assertTrue(mark_email_delivery_sent(
                db,
                second_claim,
                provider_message_id="message-123",
                now=retry_time,
            ))

            stored = db.get(EmailDigestDelivery, delivery.id)
            self.assertEqual(stored.status, "sent")
            self.assertEqual(stored.provider_message_id, "message-123")
            self.assertEqual(stored.last_error_code, None)

    def test_terminal_failure_is_not_claimed_again(self):
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        with self.Session() as db:
            delivery = create_or_get_email_delivery(
                db,
                self.user_id,
                "daily_deadline",
                "terminal-failure",
            )
            claim = claim_email_delivery(db, delivery.id, now=now)
            self.assertIsNotNone(claim)
            self.assertTrue(mark_email_delivery_failed(
                db,
                claim,
                error_code="invalid_recipient",
                error_category="permanent",
                now=now,
            ))
            self.assertIsNone(claim_email_delivery(db, delivery.id, now=now + timedelta(days=1)))

    def test_expired_claim_can_be_reclaimed(self):
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        with self.Session() as db:
            delivery = create_or_get_email_delivery(
                db,
                self.user_id,
                "daily_deadline",
                "lease-expiry",
            )
            first_claim = claim_email_delivery(
                db,
                delivery.id,
                now=now,
                lease_duration=timedelta(minutes=1),
            )
            second_claim = claim_email_delivery(
                db,
                delivery.id,
                now=now + timedelta(minutes=1),
                lease_duration=timedelta(minutes=1),
            )

            self.assertIsNotNone(first_claim)
            self.assertIsNotNone(second_claim)
            self.assertNotEqual(first_claim.claim_token, second_claim.claim_token)
            self.assertEqual(second_claim.attempt_count, 2)

    def test_conference_created_at_maps_legacy_timezone_naive_column(self):
        created_at_column = Conference.__table__.c.created_at
        self.assertFalse(created_at_column.type.timezone)
        self.assertTrue(created_at_column.nullable)
        self.assertEqual(str(created_at_column.server_default.arg), "CURRENT_TIMESTAMP")

        with self.Session() as db:
            conference = Conference(
                source="IEEE",
                event_id=7001,
                title="Timestamp mapping test",
                start_date=date(2030, 1, 2),
                end_date=date(2030, 1, 3),
            )
            db.add(conference)
            db.commit()
            db.refresh(conference)
            self.assertIsNotNone(conference.created_at)
            self.assertIsNone(conference.created_at.tzinfo)


if __name__ == "__main__":
    unittest.main()
