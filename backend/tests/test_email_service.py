import contextlib
import hashlib
import io
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from uuid import uuid4

import requests
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.email_delivery import claim_email_delivery, create_or_get_email_delivery
from app.email_service import (
    EmailConfigurationError,
    EmailDeliveryOutcomeUnknown,
    ResendEmailDeliveryService,
    _retry_at,
)
from app.models.conference import (
    EmailDigestDelivery,
    EmailUnsubscribeToken,
    User,
    UserEmailPreference,
)
from app.email_templates import EmailConference, EmailTemplateContext
from app.email_unsubscribe import process_unsubscribe_token


class ResendEmailDeliveryServiceTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        User.__table__.create(self.engine)
        UserEmailPreference.__table__.create(self.engine)
        EmailDigestDelivery.__table__.create(self.engine)
        EmailUnsubscribeToken.__table__.create(self.engine)
        self.db = Session(self.engine)
        self.user_id = uuid4()
        self.other_user_id = uuid4()
        self.db.execute(
            text("INSERT INTO users (id, email) VALUES (:id, :email)"),
            [
                {"id": self.user_id.hex, "email": "user@example.test"},
                {"id": self.other_user_id.hex, "email": "other@example.test"},
            ],
        )
        self.db.commit()
        self.db.add_all(
            [
                UserEmailPreference(
                    user_id=self.user_id,
                    daily_deadline_digest_enabled=True,
                    weekly_new_conference_digest_enabled=True,
                ),
                UserEmailPreference(
                    user_id=self.other_user_id,
                    daily_deadline_digest_enabled=True,
                    weekly_new_conference_digest_enabled=True,
                ),
            ],
        )
        self.db.commit()
        self.context = EmailTemplateContext(
            app_url="https://confcal.example",
            preferences_url="https://confcal.example/settings/email",
            unsubscribe_url=(
                "https://confcal.example/email/unsubscribe?token=test-token"
            ),
            recipient_name="Ari",
        )
        self.api_key = "re_test_key_never_real"
        self.sender = "ConfCal Test <digest@confcal.example>"
        self.retry_encryption_key = Fernet.generate_key().decode("ascii")

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def create_service(self, post, **kwargs):
        options = {
            "db": self.db,
            "api_key": self.api_key,
            "from_email": self.sender,
            "post": post,
            "retry_encryption_key": self.retry_encryption_key,
            "retry_base": timedelta(seconds=30),
            "retry_max": timedelta(minutes=2),
        }
        options.update(kwargs)
        return ResendEmailDeliveryService(**options)

    @staticmethod
    def accepted_response(message_id="re_test_message_123"):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"id": message_id}
        return response

    def test_daily_digest_sends_html_and_text_and_records_acceptance(self):
        post = Mock(return_value=self.accepted_response())
        service = self.create_service(post)

        result = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:2030-01-01",
            self.context,
            [
                EmailConference(
                    conference_id=123,
                    title="Deadline Conference",
                    days_until_deadline=3,
                    paper_deadline="2030-01-04",
                ),
            ],
        )

        self.assertEqual(result.status, "sent")
        self.assertEqual(result.provider_message_id, "re_test_message_123")
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.resend.com/emails")
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {self.api_key}")
        self.assertTrue(kwargs["headers"]["Idempotency-Key"].startswith("confcal-"))
        self.assertLessEqual(len(kwargs["headers"]["Idempotency-Key"]), 256)
        self.assertEqual(kwargs["json"]["to"], ["user@example.test"])
        self.assertIn("Deadline Conference", kwargs["json"]["html"])
        self.assertIn("Deadline Conference", kwargs["json"]["text"])
        self.assertIn(
            "List-Unsubscribe-Post",
            kwargs["json"]["headers"],
        )
        self.assertEqual(
            kwargs["json"]["headers"]["List-Unsubscribe-Post"],
            "List-Unsubscribe=One-Click",
        )
        token = re.search(
            r"/email/unsubscribe\?token=([A-Za-z0-9_-]{43})",
            kwargs["json"]["html"],
        ).group(1)
        self.assertIn(token, kwargs["json"]["text"])
        token_record = self.db.query(EmailUnsubscribeToken).one()
        self.assertEqual(token_record.stream_type, "daily_deadline_digest")
        self.assertEqual(token_record.token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn(token, repr(token_record))
        self.assertNotIn(str(self.user_id), kwargs["json"]["headers"]["List-Unsubscribe"])
        self.assertNotIn("user@example.test", kwargs["json"]["headers"]["List-Unsubscribe"])
        self.assertIn(
            f"<https://confcal.example/api/email-unsubscribe?token={token}>",
            kwargs["json"]["headers"]["List-Unsubscribe"],
        )
        self.assertEqual(kwargs["timeout"], (5.0, 20.0))
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(delivery.status, "sent")
        self.assertEqual(delivery.provider_message_id, "re_test_message_123")

    def test_weekly_digest_uses_weekly_template_and_records_message_id(self):
        post = Mock(return_value=self.accepted_response("re_weekly_456"))
        service = self.create_service(post)

        result = service.send_weekly_new_conference_digest(
            self.user_id,
            "user@example.test",
            "weekly:2030-W01",
            self.context,
            [
                EmailConference(
                    conference_id=456,
                    title="New Conference",
                    start_date="2030-02-01",
                    end_date="2030-02-03",
                    categories=("Robotics",),
                    paper_deadline="2029-12-10",
                ),
            ],
        )

        self.assertEqual(result.status, "sent")
        self.assertEqual(result.provider_message_id, "re_weekly_456")
        self.assertIn(
            "New conferences added to ConfCal",
            post.call_args.kwargs["json"]["subject"],
        )
        self.assertIn("Robotics", post.call_args.kwargs["json"]["html"])
        self.assertIn("Manage email preferences", post.call_args.kwargs["json"]["text"])
        payload = post.call_args.kwargs["json"]
        token = re.search(
            r"/email/unsubscribe\?token=([A-Za-z0-9_-]{43})",
            payload["html"],
        ).group(1)
        self.assertIn("Unsubscribe from weekly new conference digest", payload["html"])
        self.assertIn("Unsubscribe from weekly new conference digest:", payload["text"])
        token_record = self.db.query(EmailUnsubscribeToken).one()
        self.assertEqual(token_record.stream_type, "weekly_new_conference_digest")
        self.assertEqual(token_record.token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn("user@example.test", payload["headers"]["List-Unsubscribe"])

    def test_missing_credentials_fail_before_claim_or_provider_request(self):
        post = Mock()
        with patch.dict(
            "os.environ",
            {"RESEND_API_KEY": "", "RESEND_FROM_EMAIL": ""},
        ):
            service = ResendEmailDeliveryService(self.db, post=post)
            with self.assertRaises(EmailConfigurationError) as raised:
                service.send_daily_deadline_digest(
                    self.user_id,
                    "user@example.test",
                    "daily:missing-config",
                    self.context,
                    [],
                )

        self.assertNotIn(self.api_key, str(raised.exception))
        post.assert_not_called()
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

    def test_missing_retry_encryption_key_fails_before_claim(self):
        post = Mock()
        service = self.create_service(post, retry_encryption_key="")

        with self.assertRaises(EmailConfigurationError):
            service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:missing-retry-key",
                self.context,
                [],
            )

        post.assert_not_called()
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

    def test_invalid_retry_encryption_key_fails_without_exposing_key(self):
        post = Mock()
        invalid_key = "not-a-fernet-key"
        service = self.create_service(post, retry_encryption_key=invalid_key)

        with self.assertRaises(EmailConfigurationError) as raised:
            service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:invalid-retry-key",
                self.context,
                [],
            )

        self.assertNotIn(invalid_key, str(raised.exception))
        post.assert_not_called()
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

    def test_decryption_failure_is_safe_when_pending_payload_key_is_unavailable(self):
        post = Mock(side_effect=requests.Timeout("provider body must not be logged"))
        original_service = self.create_service(post)
        first = original_service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:key-rotation",
            self.context,
            [],
        )
        delivery = self.db.query(EmailDigestDelivery).one()
        encrypted_payload = delivery.retry_payload_encrypted
        replacement_key = Fernet.generate_key().decode("ascii")
        replacement_service = self.create_service(
            post,
            retry_encryption_key=replacement_key,
        )

        result = replacement_service.retry_delivery(
            delivery.id,
            now=first.retry_at,
        )

        self.assertEqual(result.status, "outcome_unknown")
        self.assertEqual(result.error_code, "retry_payload_unavailable")
        self.assertNotIn("user@example.test", encrypted_payload)
        self.assertIsNone(delivery.retry_payload_encrypted)
        self.assertNotIn("provider body", str(result))
        self.assertEqual(post.call_count, 1)

    def test_previous_encryption_key_keeps_pending_payload_decryptable(self):
        post = Mock(side_effect=requests.Timeout("provider temporarily unavailable"))
        original_service = self.create_service(post)
        first = original_service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:rotating-key",
            self.context,
            [],
        )
        delivery = self.db.query(EmailDigestDelivery).one()
        original_payload = post.call_args.kwargs["json"]
        replacement_key = Fernet.generate_key().decode("ascii")
        replacement_service = self.create_service(
            post,
            retry_encryption_key=replacement_key,
            retry_encryption_previous_keys=[self.retry_encryption_key],
        )
        post.side_effect = None
        post.return_value = self.accepted_response("re_key_rotation")

        result = replacement_service.retry_delivery(
            delivery.id,
            now=first.retry_at,
        )

        self.assertEqual(result.status, "sent")
        self.assertEqual(post.call_args.kwargs["json"], original_payload)
        self.assertEqual(post.call_count, 2)
        self.assertIsNone(delivery.retry_payload_encrypted)

    def test_timeout_is_recorded_as_uncertain_and_retry_reuses_idempotency_key(self):
        post = Mock(side_effect=requests.Timeout(f"timed out with {self.api_key}"))
        service = self.create_service(post)
        now = datetime.now(timezone.utc)

        first = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:timeout-retry",
            self.context,
            [],
            now=now,
        )
        first_key = post.call_args.kwargs["headers"]["Idempotency-Key"]

        self.assertEqual(first.status, "outcome_unknown")
        self.assertEqual(first.error_code, "resend_request_uncertain")
        self.assertIsNotNone(first.retry_at)
        record = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(record.status, "failed")
        self.assertIsNone(record.provider_message_id)
        self.assertEqual(record.last_error_category, "unknown")
        self.assertIsNone(self.db.query(EmailUnsubscribeToken).one().revoked_at)
        first_payload = post.call_args.kwargs["json"]
        first_token = re.search(
            r"/email/unsubscribe\?token=([A-Za-z0-9_-]{43})",
            first_payload["html"],
        ).group(1)
        self.assertNotIn(first_token, record.retry_payload_encrypted)
        self.assertNotIn("user@example.test", record.retry_payload_encrypted)

        post.side_effect = None
        post.return_value = self.accepted_response("re_timeout_retry")
        second = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:timeout-retry",
            EmailTemplateContext(
                app_url="https://confcal.example",
                preferences_url="https://confcal.example/settings/email",
                unsubscribe_url="https://confcal.example/email/unsubscribe",
                recipient_name="Changed Name",
            ),
            [EmailConference(conference_id=99, title="Changed conference")],
            now=first.retry_at,
        )

        self.assertEqual(second.status, "sent")
        self.assertEqual(
            post.call_args.kwargs["headers"]["Idempotency-Key"],
            first_key,
        )
        self.assertEqual(post.call_args.kwargs["json"], first_payload)
        self.assertEqual(record.attempt_count, 2)
        self.assertEqual(self.db.query(EmailUnsubscribeToken).count(), 1)
        self.assertEqual(record.retry_payload_encrypted, None)

    def test_provider_server_error_is_not_marked_successful(self):
        response = Mock()
        response.status_code = 503
        response.json.return_value = {"message": "provider details must not be stored"}
        post = Mock(return_value=response)
        service = self.create_service(post)

        result = service.send_weekly_new_conference_digest(
            self.user_id,
            "user@example.test",
            "weekly:uncertain",
            self.context,
            [],
        )

        self.assertEqual(result.status, "outcome_unknown")
        self.assertEqual(result.error_code, "resend_http_503")
        self.assertIsNotNone(result.retry_at)
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(delivery.status, "failed")
        self.assertIsNone(delivery.provider_message_id)
        self.assertNotIn("provider details", str(result))
        self.assertNotIn("provider details", delivery.last_error_code)
        original_payload = post.call_args.kwargs["json"]
        post.return_value = self.accepted_response("re_after_server_error")

        retry = service.retry_delivery(delivery.id, now=result.retry_at)

        self.assertEqual(retry.status, "sent")
        self.assertEqual(post.call_args.kwargs["json"], original_payload)
        self.assertEqual(post.call_count, 2)

    def test_expired_claim_is_recovered_with_same_encrypted_payload(self):
        post = Mock(side_effect=requests.Timeout("connection timed out"))
        service = self.create_service(post)
        now = datetime.now(timezone.utc)
        first = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:expired-claim-recovery",
            self.context,
            [],
            now=now,
        )
        delivery = self.db.query(EmailDigestDelivery).one()
        original_payload = post.call_args.kwargs["json"]
        recovery_time = first.retry_at + timedelta(minutes=6)
        delivery.status = "processing"
        delivery.claim_token = uuid4()
        delivery.claimed_at = first.retry_at
        delivery.claim_expires_at = first.retry_at + timedelta(minutes=5)
        delivery.next_attempt_at = None
        self.db.commit()

        post.side_effect = None
        post.return_value = self.accepted_response("re_expired_claim")
        result = service.retry_delivery(delivery.id, now=recovery_time)

        self.assertEqual(result.status, "sent")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.kwargs["json"], original_payload)
        self.assertEqual(delivery.attempt_count, 2)

    def test_rate_limit_is_retryable_and_permanent_rejection_is_not(self):
        rate_limited = Mock()
        rate_limited.status_code = 429
        post = Mock(return_value=rate_limited)
        service = self.create_service(post)
        now = datetime.now(timezone.utc)

        retry = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:rate-limited",
            self.context,
            [],
            now=now,
        )
        self.assertEqual(retry.status, "retry_scheduled")
        self.assertEqual(retry.error_code, "resend_http_429")
        self.assertIsNotNone(retry.retry_at)
        self.assertIsNone(self.db.query(EmailUnsubscribeToken).one().revoked_at)
        original_payload = post.call_args.kwargs["json"]
        original_idempotency_key = post.call_args.kwargs["headers"]["Idempotency-Key"]
        post.return_value = self.accepted_response("re_after_rate_limit")
        retried = service.retry_delivery(
            self.db.query(EmailDigestDelivery).one().id,
            now=retry.retry_at,
        )
        self.assertEqual(retried.status, "sent")
        self.assertEqual(post.call_args.kwargs["json"], original_payload)
        self.assertEqual(
            post.call_args.kwargs["headers"]["Idempotency-Key"],
            original_idempotency_key,
        )
        self.assertEqual(self.db.query(EmailUnsubscribeToken).count(), 1)

        rejected = Mock()
        rejected.status_code = 422
        rejected.json.return_value = {"message": "contains private provider detail"}
        post.return_value = rejected
        failure = service.send_daily_deadline_digest(
            self.other_user_id,
            "other@example.test",
            "daily:invalid-recipient",
            self.context,
            [],
        )
        self.assertEqual(failure.status, "failed")
        self.assertEqual(failure.error_code, "resend_http_422")
        self.assertIsNone(failure.retry_at)
        rejected_token = (
            self.db.query(EmailUnsubscribeToken)
            .filter_by(user_id=self.other_user_id)
            .one()
        )
        self.assertIsNotNone(rejected_token.revoked_at)

    def test_retry_stops_when_preference_is_disabled(self):
        post = Mock(side_effect=requests.Timeout("connection timed out"))
        service = self.create_service(post)
        now = datetime.now(timezone.utc)
        first = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:opted-out-retry",
            self.context,
            [],
            now=now,
        )
        delivery = self.db.query(EmailDigestDelivery).one()
        preference = self.db.get(UserEmailPreference, self.user_id)
        preference.daily_deadline_digest_enabled = False
        self.db.commit()

        result = service.retry_delivery(delivery.id, now=first.retry_at)

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_code, "email_preference_disabled")
        self.assertEqual(post.call_count, 1)
        self.assertIsNone(delivery.next_attempt_at)
        self.assertIsNone(delivery.retry_payload_encrypted)

    def test_retry_stops_when_user_unsubscribes(self):
        post = Mock(side_effect=requests.Timeout("connection timed out"))
        service = self.create_service(post)
        now = datetime.now(timezone.utc)
        first = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:unsubscribed-retry",
            self.context,
            [],
            now=now,
        )
        delivery = self.db.query(EmailDigestDelivery).one()
        original_payload = post.call_args.kwargs["json"]
        token = re.search(
            r"/email/unsubscribe\?token=([A-Za-z0-9_-]{43})",
            original_payload["html"],
        ).group(1)
        self.assertEqual(
            process_unsubscribe_token(self.db, token, now=first.retry_at),
            "unsubscribed",
        )
        preference = self.db.get(UserEmailPreference, self.user_id)
        preference.daily_deadline_digest_enabled = True
        self.db.commit()

        result = service.retry_delivery(delivery.id, now=first.retry_at)

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_code, "unsubscribe_token_inactive")
        self.assertEqual(post.call_count, 1)

    def test_retries_stop_at_maximum_attempt_count(self):
        post = Mock(side_effect=requests.Timeout("connection timed out"))
        service = self.create_service(post, max_attempts=2)
        now = datetime.now(timezone.utc)
        first = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:max-attempts",
            self.context,
            [],
            now=now,
        )
        delivery = self.db.query(EmailDigestDelivery).one()

        second = service.retry_delivery(delivery.id, now=first.retry_at)
        final = service.retry_delivery(
            delivery.id,
            now=first.retry_at + timedelta(days=1),
        )

        self.assertEqual(second.status, "outcome_unknown")
        self.assertEqual(final.status, "failed")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(delivery.attempt_count, 2)
        self.assertIsNone(delivery.next_attempt_at)

    @patch("app.email_service.random.uniform", side_effect=[16.0, 80.0])
    def test_retry_backoff_is_exponential_capped_and_jittered(self, uniform):
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        base = timedelta(seconds=30)
        maximum = timedelta(seconds=120)

        first = _retry_at(now, 1, base, maximum)
        capped = _retry_at(now, 6, base, maximum)

        self.assertEqual(first, now + timedelta(seconds=16))
        self.assertEqual(capped, now + timedelta(seconds=80))
        self.assertEqual(
            uniform.call_args_list,
            [
                unittest.mock.call(15.0, 30.0),
                unittest.mock.call(60.0, 120.0),
            ],
        )

    def test_success_response_without_message_id_remains_uncertain(self):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"message": "accepted without an id"}
        post = Mock(return_value=response)
        service = self.create_service(post)

        result = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:missing-message-id",
            self.context,
            [],
        )

        self.assertEqual(result.status, "outcome_unknown")
        self.assertEqual(result.error_code, "resend_response_unconfirmed")
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(delivery.status, "failed")
        self.assertIsNone(delivery.provider_message_id)

    @patch(
        "app.email_service.mark_email_delivery_sent",
        side_effect=SQLAlchemyError("database failure"),
    )
    def test_ledger_failure_after_acceptance_is_not_reported_as_sent(self, _mark_sent):
        post = Mock(return_value=self.accepted_response())
        service = self.create_service(post)

        with self.assertRaises(EmailDeliveryOutcomeUnknown) as raised:
            service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:ledger-write-failure",
                self.context,
                [],
            )

        self.assertNotIn(self.api_key, str(raised.exception))
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(delivery.status, "processing")
        self.assertIsNone(delivery.provider_message_id)

    def test_duplicate_active_claim_does_not_send_twice(self):
        delivery = create_or_get_email_delivery(
            self.db,
            self.user_id,
            "daily_deadline",
            "daily:already-claimed",
        )
        claim_email_delivery(self.db, delivery.id)
        post = Mock()
        service = self.create_service(post)

        result = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:already-claimed",
            self.context,
            [],
        )

        self.assertEqual(result.status, "in_progress")
        post.assert_not_called()

    def test_sent_delivery_is_not_sent_again(self):
        post = Mock(return_value=self.accepted_response())
        service = self.create_service(post)
        kwargs = {
            "user_id": self.user_id,
            "recipient_email": "user@example.test",
            "logical_key": "daily:duplicate-send",
            "context": self.context,
            "conferences": [],
        }

        first = service.send_daily_deadline_digest(**kwargs)
        second = service.send_daily_deadline_digest(**kwargs)

        self.assertEqual(first.status, "sent")
        self.assertEqual(second.status, "already_sent")
        post.assert_called_once()
        self.assertEqual(self.db.query(EmailUnsubscribeToken).count(), 1)

    def test_retry_after_resend_idempotency_window_is_stopped_as_uncertain(self):
        post = Mock(side_effect=requests.Timeout("response unavailable"))
        service = self.create_service(post)
        now = datetime.now(timezone.utc)
        first = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:expired-idempotency",
            self.context,
            [],
            now=now,
        )

        retry = service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:expired-idempotency",
            self.context,
            [],
            now=now + timedelta(days=1),
        )

        self.assertEqual(first.status, "outcome_unknown")
        self.assertEqual(retry.status, "outcome_unknown")
        self.assertEqual(retry.error_code, "resend_idempotency_window_expired")
        self.assertEqual(post.call_count, 1)
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(delivery.status, "failed")
        self.assertIsNone(delivery.next_attempt_at)

    def test_api_key_is_not_in_result_or_output(self):
        post = Mock(side_effect=requests.Timeout(f"failed {self.api_key}"))
        service = self.create_service(post)
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            result = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:no-secret-output",
                self.context,
                [],
            )

        self.assertNotIn(self.api_key, repr(result))
        self.assertNotIn(self.api_key, output.getvalue())


if __name__ == "__main__":
    unittest.main()
