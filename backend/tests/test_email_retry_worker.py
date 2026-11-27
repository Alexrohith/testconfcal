import contextlib
import io
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.email_service import EmailDeliveryResult
from app.models.conference import EmailDigestDelivery, User
from scripts.retry_email_deliveries import (
    _print_summary,
    process_email_delivery_retries,
)


class EmailRetryWorkerTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        User.__table__.create(self.engine)
        EmailDigestDelivery.__table__.create(self.engine)
        self.db = Session(self.engine)
        self.user_id = uuid4()
        self.db.execute(
            text("INSERT INTO users (id, email) VALUES (:id, :email)"),
            {"id": self.user_id.hex, "email": "private@example.test"},
        )
        self.db.commit()
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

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

    def test_selects_only_due_retries_and_expired_claims(self):
        due = self._delivery(
            "due",
            status="failed",
            attempt_count=1,
            next_attempt_at=self.now - timedelta(minutes=1),
        )
        expired = self._delivery(
            "expired",
            status="processing",
            attempt_count=2,
            claim_token=uuid4(),
            claimed_at=self.now - timedelta(minutes=10),
            claim_expires_at=self.now - timedelta(minutes=5),
        )
        self._delivery(
            "future",
            status="failed",
            attempt_count=1,
            next_attempt_at=self.now + timedelta(minutes=1),
        )
        self._delivery(
            "active",
            status="processing",
            attempt_count=1,
            claim_token=uuid4(),
            claimed_at=self.now,
            claim_expires_at=self.now + timedelta(minutes=5),
        )
        self._delivery("pending", status="pending", attempt_count=0)
        self._delivery(
            "sent",
            status="sent",
            attempt_count=1,
            sent_at=self.now,
        )
        service = Mock()

        def retry_delivery(delivery_id, now):
            self.assertEqual(now, self.now)
            return EmailDeliveryResult(delivery_id, "sent")

        service.retry_delivery.side_effect = retry_delivery

        summary = process_email_delivery_retries(
            self.db,
            email_service=service,
            now=self.now,
        )

        self.assertEqual(summary.eligible_deliveries, 2)
        self.assertEqual(summary.processed_deliveries, 2)
        self.assertEqual(summary.sent, 2)
        self.assertEqual(summary.failed, 0)
        self.assertCountEqual(
            [call.args[0] for call in service.retry_delivery.call_args_list],
            [due.id, expired.id],
        )

    def test_worker_logs_aggregate_counts_without_personal_data(self):
        summary = type(
            "Summary",
            (),
            {
                "eligible_deliveries": 1,
                "processed_deliveries": 1,
                "sent": 0,
                "already_sent": 0,
                "retry_scheduled": 0,
                "retry_deferred": 0,
                "in_progress": 0,
                "failed": 1,
                "outcome_unknown": 0,
            },
        )()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _print_summary(summary, "execution-123", 1.25)

        self.assertIn("failed=1", output.getvalue())
        self.assertIn("execution_id=execution-123", output.getvalue())
        self.assertIn("duration_seconds=1.250", output.getvalue())
        self.assertIn("stream=email_retry", output.getvalue())
        self.assertNotIn("private@example.test", output.getvalue())
        self.assertNotIn(str(self.user_id), output.getvalue())

    def test_batch_size_and_clock_are_validated(self):
        with self.assertRaises(ValueError):
            process_email_delivery_retries(self.db, batch_size=0, now=self.now)
        with self.assertRaises(ValueError):
            process_email_delivery_retries(
                self.db,
                batch_size=True,
                now=self.now,
            )
        with self.assertRaises(ValueError):
            process_email_delivery_retries(
                self.db,
                now=datetime(2030, 1, 1),
            )

    def test_retry_payload_migration_has_a_rollback_companion(self):
        migration_directory = Path(__file__).resolve().parents[1] / "migrations"
        migration = (
            migration_directory / "008_email_delivery_retry_payload.sql"
        ).read_text(encoding="utf-8")
        rollback = (
            migration_directory
            / "rollback"
            / "008_email_delivery_retry_payload.sql"
        ).read_text(encoding="utf-8")

        self.assertIn("ADD COLUMN first_attempt_at TIMESTAMPTZ", migration)
        self.assertIn("ADD COLUMN retry_payload_encrypted TEXT", migration)
        self.assertIn("DROP COLUMN IF EXISTS retry_payload_encrypted", rollback)
        self.assertIn("DROP COLUMN IF EXISTS first_attempt_at", rollback)


if __name__ == "__main__":
    unittest.main()
