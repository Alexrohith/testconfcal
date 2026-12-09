import contextlib
import hashlib
import io
import json
import re
import smtplib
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

from app.email_delivery import (
    RESEND_DAILY_DIGEST_LIMIT,
    RESEND_DAILY_EMAIL_LIMIT,
    RESEND_MONTHLY_EMAIL_LIMIT,
    claim_email_delivery,
    create_or_get_email_delivery,
)
from app.email_service import (
    EmailConfigurationError,
    EmailDeliveryOutcomeUnknown,
    EmailDeliveryService,
    ResendEmailDeliveryService,
    create_email_delivery_service,
    _retry_at,
)
from app.models.conference import (
    EmailDigestDelivery,
    EmailGmailQuotaLock,
    EmailGmailQuotaReservation,
    EmailResendQuotaReservation,
    EmailResendQuotaUsage,
    EmailUnsubscribeToken,
    User,
    UserEmailPreference,
)
from app.email_templates import EmailConference, EmailTemplateContext, RenderedEmail
from app.email_unsubscribe import process_unsubscribe_token
from scripts.retry_email_deliveries import process_email_delivery_retries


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
        EmailGmailQuotaLock.__table__.create(self.engine)
        EmailGmailQuotaReservation.__table__.create(self.engine)
        EmailResendQuotaUsage.__table__.create(self.engine)
        EmailResendQuotaReservation.__table__.create(self.engine)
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

    def create_smtp_service(self, **kwargs):
        options = {
            "db": self.db,
            "provider": "smtp",
            "smtp_username": "confcal-test@gmail.com",
            "smtp_password": "fake-app-password-for-tests",
            "smtp_from_email": "confcal-test@gmail.com",
            "retry_encryption_key": self.retry_encryption_key,
            "retry_encryption_previous_keys": (),
            "retry_base": timedelta(seconds=30),
            "retry_max": timedelta(minutes=2),
        }
        options.update(kwargs)
        return EmailDeliveryService(**options)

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

    def test_digest_quota_exhaustion_defers_without_losing_ledger_or_payload(self):
        now = datetime(2030, 1, 1, 23, 30, tzinfo=timezone.utc)
        self.db.add(
            EmailResendQuotaUsage(
                period_type="day",
                period_start=now.date(),
                used_count=85,
                digest_count=85,
            )
        )
        self.db.commit()
        post = Mock(return_value=self.accepted_response())
        service = self.create_service(post)

        with patch("app.email_service.smtplib.SMTP") as smtp_factory:
            with patch("app.email_service._current_quota_time", return_value=now):
                result = service.send_daily_deadline_digest(
                    self.user_id,
                    "user@example.test",
                    "daily:quota-deferred",
                    self.context,
                    [],
                    now=now,
                )
                duplicate = service.send_daily_deadline_digest(
                    self.user_id,
                    "user@example.test",
                    "daily:quota-deferred",
                    self.context,
                    [],
                    now=now + timedelta(minutes=5),
                )

        self.assertEqual(result.status, "retry_scheduled")
        self.assertEqual(
            result.error_code,
            "resend_daily_digest_target_reached",
        )
        self.assertEqual(
            result.retry_at,
            datetime(2030, 1, 2, tzinfo=timezone.utc),
        )
        self.assertEqual(duplicate.status, "retry_deferred")
        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 1)
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(delivery.status, "failed")
        self.assertEqual(delivery.attempt_count, 0)
        self.assertIsNotNone(delivery.next_attempt_at)
        self.assertIsNotNone(delivery.retry_payload_encrypted)
        self.assertIsNone(self.db.query(EmailUnsubscribeToken).one().revoked_at)
        post.assert_not_called()
        smtp_factory.assert_not_called()

    def test_rendered_essential_email_uses_reserved_daily_capacity(self):
        now = datetime(2030, 1, 1, 23, 30, tzinfo=timezone.utc)
        self.db.add(
            EmailResendQuotaUsage(
                period_type="day",
                period_start=now.date(),
                used_count=85,
                digest_count=85,
            )
        )
        preferences = self.db.get(UserEmailPreference, self.user_id)
        preferences.daily_deadline_digest_enabled = False
        preferences.weekly_new_conference_digest_enabled = False
        self.db.commit()
        rate_limited = Mock()
        rate_limited.status_code = 429
        post = Mock(side_effect=[rate_limited, self.accepted_response()])
        service = self.create_service(post)

        with patch("app.email_service._current_quota_time", return_value=now):
            result = service.send_rendered_email(
                self.user_id,
                "user@example.test",
                "transactional",
                "transactional:essential",
                RenderedEmail("Essential notice", "<p>Notice</p>", "Notice"),
                now=now,
            )
            delivery = self.db.query(EmailDigestDelivery).one()
            retry = service.retry_delivery(delivery.id, now=result.retry_at)

        self.assertEqual(result.status, "retry_scheduled")
        self.assertEqual(retry.status, "sent")
        daily_usage = self.db.get(
            EmailResendQuotaUsage,
            ("day", now.date()),
        )
        self.assertEqual(daily_usage.used_count, 86)
        self.assertEqual(daily_usage.digest_count, 85)
        reservations = (
            self.db.query(EmailResendQuotaReservation)
            .order_by(EmailResendQuotaReservation.attempt_count)
            .all()
        )
        self.assertEqual(
            [(item.priority, item.status) for item in reservations],
            [("essential", "released"), ("essential", "consumed")],
        )
        self.assertEqual(self.db.query(EmailUnsubscribeToken).count(), 0)
        post.assert_called()
        self.assertEqual(post.call_count, 2)

    def _assert_quota_deferred_delivery_recovers(
        self,
        usage,
        first_attempt_at,
        retry_at,
        expected_error_code,
        logical_key,
    ):
        self.db.add(usage)
        self.db.commit()
        post = Mock(return_value=self.accepted_response())
        service = self.create_service(post)

        with patch(
            "app.email_service._current_quota_time",
            return_value=first_attempt_at,
        ):
            deferred = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                logical_key,
                self.context,
                [],
                now=first_attempt_at,
            )

        delivery = self.db.query(EmailDigestDelivery).one()
        retained_payload = delivery.retry_payload_encrypted
        self.assertEqual(deferred.status, "retry_scheduled")
        self.assertEqual(deferred.error_code, expected_error_code)
        self.assertEqual(delivery.attempt_count, 0)
        self.assertIsNotNone(retained_payload)
        self.assertEqual(
            delivery.next_attempt_at.replace(tzinfo=timezone.utc),
            retry_at,
        )
        post.assert_not_called()

        with (
            patch(
                "app.email_service._current_quota_time",
                return_value=retry_at,
            ),
            patch("scripts.retry_email_deliveries.require_staging_worker_scope"),
        ):
            summary = process_email_delivery_retries(
                self.db,
                email_service=service,
                now=retry_at,
            )

        self.db.refresh(delivery)
        self.assertEqual(summary.processed_deliveries, 1)
        self.assertEqual(summary.sent, 1)
        self.assertEqual(delivery.status, "sent")
        self.assertIsNone(delivery.next_attempt_at)
        self.assertIsNone(delivery.retry_payload_encrypted)
        reservation = self.db.query(EmailResendQuotaReservation).one()
        self.assertEqual(reservation.status, "consumed")
        self.assertEqual(reservation.attempt_count, 1)
        post.assert_called_once()

    def test_daily_quota_deferred_first_attempt_is_retried_after_reset(self):
        first_attempt_at = datetime(2030, 7, 10, 23, 59, tzinfo=timezone.utc)
        retry_at = datetime(2030, 7, 11, 0, 0, tzinfo=timezone.utc)
        self._assert_quota_deferred_delivery_recovers(
            EmailResendQuotaUsage(
                period_type="day",
                period_start=first_attempt_at.date(),
                used_count=RESEND_DAILY_EMAIL_LIMIT,
                digest_count=RESEND_DAILY_DIGEST_LIMIT,
            ),
            first_attempt_at,
            retry_at,
            "resend_daily_quota_exhausted",
            "daily:deferred-retry-after-daily-reset",
        )

    def test_monthly_quota_deferred_first_attempt_is_retried_after_reset(self):
        first_attempt_at = datetime(2030, 7, 31, 23, 59, tzinfo=timezone.utc)
        retry_at = datetime(2030, 8, 1, 0, 0, tzinfo=timezone.utc)
        self._assert_quota_deferred_delivery_recovers(
            EmailResendQuotaUsage(
                period_type="month",
                period_start=first_attempt_at.date().replace(day=1),
                used_count=RESEND_MONTHLY_EMAIL_LIMIT,
                digest_count=RESEND_MONTHLY_EMAIL_LIMIT,
            ),
            first_attempt_at,
            retry_at,
            "resend_monthly_quota_exhausted",
            "daily:deferred-retry-after-monthly-reset",
        )

    def test_retry_quota_exhaustion_waits_for_reset_and_reserves_again(self):
        first_attempt_at = datetime(2030, 7, 10, 23, 59, tzinfo=timezone.utc)
        next_day = datetime(2030, 7, 11, 0, 0, tzinfo=timezone.utc)
        rate_limited = Mock()
        rate_limited.status_code = 429
        post = Mock(side_effect=[rate_limited, self.accepted_response()])
        service = self.create_service(post)

        with patch(
            "app.email_service._current_quota_time",
            return_value=first_attempt_at,
        ):
            first = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:retry-quota-reset",
                self.context,
                [],
                now=first_attempt_at,
            )

        self.assertEqual(first.status, "retry_scheduled")
        delivery = self.db.query(EmailDigestDelivery).one()
        previous_day_usage = self.db.get(
            EmailResendQuotaUsage,
            ("day", first_attempt_at.date()),
        )
        previous_day_usage.used_count = RESEND_DAILY_EMAIL_LIMIT
        previous_day_usage.digest_count = RESEND_DAILY_DIGEST_LIMIT
        self.db.commit()

        with patch(
            "app.email_service._current_quota_time",
            return_value=first_attempt_at + timedelta(seconds=30),
        ):
            deferred = service.retry_delivery(
                delivery.id,
                now=first.retry_at,
            )

        self.assertEqual(deferred.status, "retry_scheduled")
        self.assertEqual(deferred.error_code, "resend_daily_quota_exhausted")
        self.assertEqual(post.call_count, 1)
        self.db.refresh(delivery)
        self.assertEqual(
            delivery.next_attempt_at.replace(tzinfo=timezone.utc),
            next_day,
        )

        with patch(
            "app.email_service._current_quota_time",
            return_value=next_day,
        ):
            recovered = service.retry_delivery(delivery.id, now=next_day)

        self.assertEqual(recovered.status, "sent")
        self.assertEqual(post.call_count, 2)
        next_day_usage = self.db.get(
            EmailResendQuotaUsage,
            ("day", next_day.date()),
        )
        self.assertEqual(next_day_usage.used_count, 1)
        self.assertEqual(next_day_usage.digest_count, 1)
        reservations = (
            self.db.query(EmailResendQuotaReservation)
            .order_by(EmailResendQuotaReservation.attempt_count)
            .all()
        )
        self.assertEqual(
            [(item.attempt_count, item.status) for item in reservations],
            [(1, "released"), (2, "consumed")],
        )

    def test_digest_quota_uses_current_utc_day_after_worker_crosses_midnight(self):
        worker_started_at = datetime(2030, 7, 10, 23, 59, tzinfo=timezone.utc)
        reservation_time = datetime(2030, 7, 11, 0, 0, 5, tzinfo=timezone.utc)
        self.db.add(
            EmailResendQuotaUsage(
                period_type="day",
                period_start=worker_started_at.date(),
                used_count=100,
                digest_count=85,
            )
        )
        self.db.commit()
        post = Mock(return_value=self.accepted_response())
        service = self.create_service(post)

        with patch(
            "app.email_service._current_quota_time",
            return_value=reservation_time,
        ):
            result = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:midnight-rollover",
                self.context,
                [],
                now=worker_started_at,
            )

        self.assertEqual(result.status, "sent")
        previous_day = self.db.get(
            EmailResendQuotaUsage,
            ("day", worker_started_at.date()),
        )
        current_day = self.db.get(
            EmailResendQuotaUsage,
            ("day", reservation_time.date()),
        )
        self.assertEqual(previous_day.used_count, 100)
        self.assertEqual(current_day.used_count, 1)
        reservation = self.db.query(EmailResendQuotaReservation).one()
        self.assertEqual(reservation.period_day, reservation_time.date())
        self.assertEqual(
            reservation.period_month,
            reservation_time.date().replace(day=1),
        )

    def test_digest_quota_uses_current_utc_month_after_worker_crosses_month(self):
        worker_started_at = datetime(2030, 1, 31, 23, 59, tzinfo=timezone.utc)
        reservation_time = datetime(2030, 2, 1, 0, 0, 5, tzinfo=timezone.utc)
        self.db.add(
            EmailResendQuotaUsage(
                period_type="month",
                period_start=worker_started_at.date().replace(day=1),
                used_count=3000,
                digest_count=3000,
            )
        )
        self.db.commit()
        post = Mock(return_value=self.accepted_response())
        service = self.create_service(post)

        with patch(
            "app.email_service._current_quota_time",
            return_value=reservation_time,
        ):
            result = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:month-rollover",
                self.context,
                [],
                now=worker_started_at,
            )

        self.assertEqual(result.status, "sent")
        previous_month = self.db.get(
            EmailResendQuotaUsage,
            ("month", worker_started_at.date().replace(day=1)),
        )
        current_month = self.db.get(
            EmailResendQuotaUsage,
            ("month", reservation_time.date().replace(day=1)),
        )
        self.assertEqual(previous_month.used_count, 3000)
        self.assertEqual(current_month.used_count, 1)
        reservation = self.db.query(EmailResendQuotaReservation).one()
        self.assertEqual(
            reservation.period_day,
            reservation_time.date(),
        )
        self.assertEqual(
            reservation.period_month,
            reservation_time.date().replace(day=1),
        )

    def test_smtp_sends_multipart_digest_and_records_acceptance(self):
        smtp = Mock()
        smtp.send_message.return_value = {}
        smtp.close.side_effect = OSError("private socket detail")
        service = self.create_smtp_service()

        with self.assertLogs("app.email_service", level="WARNING") as log_output:
            with patch(
                "app.email_service.smtplib.SMTP",
                return_value=smtp,
            ) as smtp_factory:
                result = service.send_daily_deadline_digest(
                    self.user_id,
                    "user@example.test",
                    "daily:smtp-success",
                    self.context,
                    [
                        EmailConference(
                            conference_id=123,
                            title="SMTP Conference",
                            days_until_deadline=3,
                            paper_deadline="2030-01-04",
                        ),
                    ],
                )

        self.assertEqual(result.status, "sent")
        self.assertEqual(
            log_output.output,
            ["WARNING:app.email_service:SMTP connection close failed"],
        )
        self.assertTrue(result.provider_message_id.startswith("<"))
        smtp_factory.assert_called_once_with("smtp.gmail.com", 587, timeout=20.0)
        self.assertEqual(smtp.ehlo.call_count, 2)
        smtp.starttls.assert_called_once()
        smtp.login.assert_called_once_with(
            "confcal-test@gmail.com",
            "fake-app-password-for-tests",
        )
        smtp_message = smtp.send_message.call_args.args[0]
        self.assertEqual(smtp_message["From"], "confcal-test@gmail.com")
        self.assertEqual(smtp_message["To"], "user@example.test")
        self.assertEqual(smtp_message["Message-ID"], result.provider_message_id)
        self.assertEqual(smtp_message.get_content_type(), "multipart/alternative")
        self.assertIn("SMTP Conference", smtp_message.get_body(("html",)).get_content())
        self.assertIn("SMTP Conference", smtp_message.get_body(("plain",)).get_content())
        self.assertEqual(
            smtp_message["List-Unsubscribe-Post"],
            "List-Unsubscribe=One-Click",
        )
        self.assertIn(
            "<https://confcal.example/api/email-unsubscribe?token=",
            smtp_message["List-Unsubscribe"],
        )
        smtp.send_message.assert_called_once()
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(delivery.status, "sent")
        self.assertEqual(delivery.provider_message_id, result.provider_message_id)
        gmail_reservation = self.db.query(EmailGmailQuotaReservation).one()
        self.assertEqual(gmail_reservation.status, "consumed")
        self.assertEqual(
            self.db.query(EmailResendQuotaUsage).count(),
            0,
        )

    def test_smtp_authentication_error_is_permanent_and_safe(self):
        smtp = Mock()
        smtp.login.side_effect = smtplib.SMTPAuthenticationError(
            535,
            b"private authentication response",
        )
        service = self.create_smtp_service()

        with patch("app.email_service.smtplib.SMTP", return_value=smtp):
            result = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:smtp-auth-failure",
                self.context,
                [],
            )

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_code, "smtp_authentication_failed")
        self.assertIsNone(result.retry_at)
        self.assertNotIn("fake-app-password-for-tests", repr(result))
        smtp.send_message.assert_not_called()
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertIsNone(delivery.next_attempt_at)
        self.assertIsNotNone(self.db.query(EmailUnsubscribeToken).one().revoked_at)

    def test_smtp_temporary_rejection_retries_but_permanent_rejection_does_not(self):
        temporary_smtp = Mock()
        temporary_smtp.send_message.side_effect = smtplib.SMTPDataError(
            451,
            b"temporary rejection",
        )
        accepted_smtp = Mock()
        accepted_smtp.send_message.return_value = {}
        permanent_smtp = Mock()
        permanent_smtp.send_message.side_effect = smtplib.SMTPRecipientsRefused(
            {"other@example.test": (550, b"permanent rejection")},
        )
        service = self.create_smtp_service()

        with patch(
            "app.email_service.smtplib.SMTP",
            side_effect=[temporary_smtp, accepted_smtp, permanent_smtp],
        ):
            retry = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:smtp-temporary-rejection",
                self.context,
                [],
            )
            retry_message_id = (
                temporary_smtp.send_message.call_args.args[0]["Message-ID"]
            )
            sent = service.retry_delivery(
                self.db.query(EmailDigestDelivery).one().id,
                now=retry.retry_at,
            )
            rejected = service.send_daily_deadline_digest(
                self.other_user_id,
                "other@example.test",
                "daily:smtp-permanent-rejection",
                self.context,
                [],
            )

        self.assertEqual(retry.status, "retry_scheduled")
        self.assertEqual(retry.error_code, "smtp_rejected_451")
        self.assertEqual(sent.status, "sent")
        self.assertEqual(
            accepted_smtp.send_message.call_args.args[0]["Message-ID"],
            retry_message_id,
        )
        self.assertEqual(rejected.status, "failed")
        self.assertEqual(rejected.error_code, "smtp_rejected_550")
        self.assertIsNone(rejected.retry_at)

    def test_smtp_connection_failure_is_retryable_before_message_submission(self):
        service = self.create_smtp_service()
        retry_smtp = Mock()
        retry_smtp.send_message.return_value = {}

        with patch(
            "app.email_service.smtplib.SMTP",
            side_effect=[TimeoutError("connection timed out"), retry_smtp],
        ) as smtp_factory:
            result = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:smtp-connect-failure",
                self.context,
                [],
            )
            retry = service.retry_delivery(
                self.db.query(EmailDigestDelivery).one().id,
                now=result.retry_at,
            )

        self.assertEqual(result.status, "retry_scheduled")
        self.assertEqual(result.error_code, "smtp_connection_failed")
        self.assertIsNotNone(result.retry_at)
        self.assertEqual(retry.status, "sent")
        smtp_factory.assert_called()
        self.assertEqual(smtp_factory.call_count, 2)
        retry_smtp.send_message.assert_called_once()

    def test_smtp_uncertain_send_is_not_retried(self):
        smtp = Mock()
        smtp.send_message.side_effect = smtplib.SMTPServerDisconnected(
            "connection lost during submission",
        )
        service = self.create_smtp_service()

        with patch("app.email_service.smtplib.SMTP", return_value=smtp):
            result = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:smtp-uncertain",
                self.context,
                [],
            )
            retry = service.retry_delivery(
                self.db.query(EmailDigestDelivery).one().id,
            )

        self.assertEqual(result.status, "outcome_unknown")
        self.assertEqual(result.error_code, "smtp_delivery_uncertain")
        self.assertIsNone(result.retry_at)
        self.assertEqual(retry.status, "failed")
        smtp.send_message.assert_called_once()
        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertIsNone(delivery.next_attempt_at)
        self.assertIsNone(delivery.retry_payload_encrypted)

    def test_provider_factory_selects_smtp_and_legacy_resend_snapshots_stay_resend(self):
        settings = {
            "EMAIL_PROVIDER": "smtp",
            "SMTP_USERNAME": "confcal-test@gmail.com",
            "SMTP_PASSWORD": "fake-app-password-for-tests",
            "SMTP_FROM_EMAIL": "confcal-test@gmail.com",
            "RESEND_API_KEY": self.api_key,
            "RESEND_FROM_EMAIL": self.sender,
            "EMAIL_RETRY_ENCRYPTION_KEY": self.retry_encryption_key,
        }
        with patch(
            "app.email_service.get_setting",
            side_effect=lambda name, default="": settings.get(name, default),
        ):
            service = create_email_delivery_service(self.db)
        self.assertEqual(service._provider, "smtp")
        settings["EMAIL_PROVIDER"] = "resend"
        with patch(
            "app.email_service.get_setting",
            side_effect=lambda name, default="": settings.get(name, default),
        ):
            resend_selected = create_email_delivery_service(self.db)
        self.assertEqual(resend_selected._provider, "resend")

        post = Mock(side_effect=requests.Timeout("response unavailable"))
        resend_service = self.create_service(post)
        first = resend_service.send_daily_deadline_digest(
            self.user_id,
            "user@example.test",
            "daily:legacy-resend-retry",
            self.context,
            [],
        )
        delivery = self.db.query(EmailDigestDelivery).one()
        snapshot = json.loads(
            resend_service._retry_cipher().decrypt(
                delivery.retry_payload_encrypted.encode("ascii"),
            ).decode("utf-8"),
        )
        snapshot.pop("provider")
        snapshot.pop("smtp_message_id")
        delivery.retry_payload_encrypted = resend_service._retry_cipher().encrypt(
            json.dumps(snapshot, separators=(",", ":")).encode("utf-8"),
        ).decode("ascii")
        self.db.commit()

        post.side_effect = None
        post.return_value = self.accepted_response("re_legacy_retry")
        smtp_service = self.create_smtp_service(
            api_key=self.api_key,
            from_email=self.sender,
            post=post,
        )
        with patch("app.email_service.smtplib.SMTP") as smtp_factory:
            result = smtp_service.retry_delivery(delivery.id, now=first.retry_at)

        self.assertEqual(result.status, "sent")
        self.assertEqual(result.provider_message_id, "re_legacy_retry")
        self.assertEqual(post.call_count, 2)
        smtp_factory.assert_not_called()

    def test_production_factory_sends_and_retries_with_gmail_smtp(self):
        settings = {
            "EMAIL_PROVIDER": "smtp",
            "SMTP_HOST": "smtp.gmail.com",
            "SMTP_PORT": "587",
            "SMTP_USE_TLS": "true",
            "SMTP_USERNAME": "confcal-test@gmail.com",
            "SMTP_PASSWORD": "fake-app-password-for-tests",
            "SMTP_FROM_EMAIL": "confcal-test@gmail.com",
            "RESEND_API_KEY": self.api_key,
            "RESEND_FROM_EMAIL": self.sender,
            "EMAIL_RETRY_ENCRYPTION_KEY": self.retry_encryption_key,
            "EMAIL_RETRY_ENCRYPTION_PREVIOUS_KEYS": "",
        }
        smtp_before_submission = Mock()
        smtp_before_submission.ehlo.side_effect = OSError("connection interrupted")
        smtp_after_retry = Mock()
        smtp_after_retry.send_message.return_value = {}

        with (
            patch.dict("os.environ", {"CONFCAL_ENV": "production"}),
            patch(
                "app.email_service.get_setting",
                side_effect=lambda name, default="": settings.get(name, default),
            ),
            patch(
                "app.email_service.smtplib.SMTP",
                side_effect=[smtp_before_submission, smtp_after_retry],
            ) as smtp_factory,
        ):
            service = create_email_delivery_service(self.db)
            first = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:production-smtp-quota",
                self.context,
                [],
                now=datetime(2030, 7, 10, 12, 0, tzinfo=timezone.utc),
            )
            retry = service.retry_delivery(
                first.delivery_id,
                now=first.retry_at,
            )

        self.assertEqual(first.status, "retry_scheduled")
        self.assertEqual(retry.status, "sent")
        self.assertEqual(smtp_factory.call_count, 2)
        self.assertEqual(smtp_factory.call_args_list[0].args[:2], ("smtp.gmail.com", 587))
        self.assertEqual(smtp_factory.call_args_list[1].args[:2], ("smtp.gmail.com", 587))
        smtp_after_retry.starttls.assert_called_once()
        self.assertEqual(
            self.db.query(EmailGmailQuotaReservation)
            .filter_by(status="consumed")
            .count(),
            1,
        )
        self.assertEqual(
            self.db.query(EmailGmailQuotaReservation)
            .filter_by(status="released")
            .count(),
            1,
        )
        self.assertEqual(self.db.query(EmailResendQuotaUsage).count(), 0)

    def test_smtp_transport_uses_configured_host_and_port(self):
        settings = {
            "SMTP_HOST": "smtp.example.test",
            "SMTP_PORT": "2525",
            "SMTP_USE_TLS": "true",
        }
        smtp = Mock()
        smtp.send_message.return_value = {}
        service = self.create_smtp_service()

        with (
            patch(
                "app.email_service.get_setting",
                side_effect=lambda name, default="": settings.get(name, default),
            ),
            patch("app.email_service.smtplib.SMTP", return_value=smtp) as smtp_factory,
        ):
            result = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:smtp-configured-endpoint",
                self.context,
                [],
            )

        self.assertEqual(result.status, "sent")
        self.assertEqual(smtp_factory.call_args.args[:2], ("smtp.example.test", 2525))
        smtp.starttls.assert_called_once()

    def test_smtp_transport_rejects_disabled_tls(self):
        settings = {"SMTP_USE_TLS": "false"}
        service = self.create_smtp_service()

        with patch(
            "app.email_service.get_setting",
            side_effect=lambda name, default="": settings.get(name, default),
        ):
            with self.assertRaisesRegex(EmailConfigurationError, "must be true"):
                service.send_daily_deadline_digest(
                    self.user_id,
                    "user@example.test",
                    "daily:smtp-tls-required",
                    self.context,
                    [],
                )

        self.assertEqual(self.db.query(EmailDigestDelivery).count(), 0)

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

    def test_uncertain_retry_reuses_its_consumed_quota_reservation(self):
        now = datetime(2030, 7, 10, 12, 0, tzinfo=timezone.utc)
        post = Mock(
            side_effect=[
                requests.Timeout("provider response was uncertain"),
                self.accepted_response("re_uncertain_retry"),
            ],
        )
        service = self.create_service(post)

        with patch("app.email_service._current_quota_time", return_value=now):
            first = service.send_daily_deadline_digest(
                self.user_id,
                "user@example.test",
                "daily:uncertain-quota-retry",
                self.context,
                [],
                now=now,
            )
            delivery = self.db.query(EmailDigestDelivery).one()
            retry = service.retry_delivery(delivery.id, now=first.retry_at)

        self.assertEqual(first.status, "outcome_unknown")
        self.assertEqual(retry.status, "sent")
        self.assertEqual(post.call_count, 2)
        daily_usage = self.db.get(
            EmailResendQuotaUsage,
            ("day", now.date()),
        )
        self.assertEqual(daily_usage.used_count, 1)
        self.assertEqual(daily_usage.digest_count, 1)
        reservations = self.db.query(EmailResendQuotaReservation).all()
        self.assertEqual(len(reservations), 1)
        self.assertEqual(reservations[0].attempt_count, 1)
        self.assertEqual(reservations[0].status, "consumed")

    def test_legacy_encrypted_retry_without_quota_history_reserves_before_send(self):
        now = datetime(2030, 7, 10, 12, 0, tzinfo=timezone.utc)
        post = Mock(return_value=self.accepted_response("re_legacy_quota_retry"))
        service = self.create_service(post)
        logical_key = "transactional:legacy-quota-retry"
        delivery = create_or_get_email_delivery(
            self.db,
            self.user_id,
            "transactional",
            logical_key,
        )
        snapshot = {
            "version": 1,
            "provider": "resend",
            "quota_priority": "essential",
            "smtp_message_id": None,
            "user_id": str(self.user_id),
            "stream_type": "transactional",
            "logical_key": logical_key,
            "payload": {
                "from": self.sender,
                "to": ["user@example.test"],
                "subject": "Legacy retry",
                "html": "<p>Legacy retry</p>",
                "text": "Legacy retry",
            },
            "unsubscribe_token_hash": None,
        }
        delivery.status = "failed"
        delivery.attempt_count = 1
        delivery.first_attempt_at = now
        delivery.next_attempt_at = now
        delivery.retry_payload_encrypted = service._retry_cipher().encrypt(
            json.dumps(snapshot, separators=(",", ":")).encode(),
        ).decode("ascii")
        self.db.commit()

        with patch("app.email_service._current_quota_time", return_value=now):
            result = service.retry_delivery(
                delivery.id,
                now=now + timedelta(seconds=30),
            )

        self.assertEqual(result.status, "sent")
        self.assertEqual(post.call_count, 1)
        daily_usage = self.db.get(
            EmailResendQuotaUsage,
            ("day", now.date()),
        )
        self.assertEqual(daily_usage.used_count, 1)
        self.assertEqual(daily_usage.digest_count, 0)
        reservation = self.db.query(EmailResendQuotaReservation).one()
        self.assertEqual(reservation.attempt_count, 2)
        self.assertEqual(reservation.status, "consumed")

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

    @patch(
        "app.email_service.mark_email_delivery_sent",
        side_effect=SQLAlchemyError("database failure"),
    )
    def test_smtp_acceptance_then_expired_lease_is_not_resent(self, _mark_sent):
        service = self.create_smtp_service()
        smtp = Mock()
        smtp.send_message.return_value = {}
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)

        with patch("app.email_service.smtplib.SMTP", return_value=smtp):
            with self.assertRaises(EmailDeliveryOutcomeUnknown):
                service.send_daily_deadline_digest(
                    self.user_id,
                    "user@example.test",
                    "daily:smtp-ledger-write-failure",
                    self.context,
                    [],
                    now=now,
                )

        delivery = self.db.query(EmailDigestDelivery).one()
        self.assertEqual(delivery.status, "processing")
        smtp.send_message.assert_called_once()

        delivery.claim_expires_at = now - timedelta(seconds=1)
        self.db.commit()
        summary = process_email_delivery_retries(
            self.db,
            email_service=service,
            now=now + timedelta(minutes=6),
            delivery_ids=[delivery.id],
        )

        self.assertEqual(summary.eligible_deliveries, 1)
        self.assertEqual(summary.processed_deliveries, 1)
        self.assertEqual(summary.outcome_unknown, 1)
        self.assertEqual(delivery.status, "failed")
        self.assertEqual(delivery.last_error_category, "unknown")
        self.assertEqual(
            delivery.last_error_code,
            "smtp_expired_processing_outcome_unknown",
        )
        self.assertIsNone(delivery.next_attempt_at)
        self.assertIsNone(delivery.retry_payload_encrypted)
        smtp.send_message.assert_called_once()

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
