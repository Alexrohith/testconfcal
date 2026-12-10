import contextlib
import io
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import StaticPool

from scripts import send_test_digest_email


class SendTestDigestEmailTests(unittest.TestCase):
    def test_creates_email_service_tables_in_isolated_database(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        try:
            send_test_digest_email._create_test_database_schema(engine)

            self.assertEqual(
                set(inspect(engine).get_table_names()),
                {
                    "users",
                    "user_email_preferences",
                    "email_digest_deliveries",
                    "email_gmail_quota_locks",
                    "email_gmail_quota_reservations",
                    "email_unsubscribe_tokens",
                },
            )
        finally:
            engine.dispose()

    def test_requires_explicit_send_confirmation_before_creating_database(self):
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            patch("scripts.send_test_digest_email.create_engine") as create_engine,
            patch("scripts.send_test_digest_email.EmailDeliveryService") as service,
        ):
            result = send_test_digest_email.main([])

        self.assertEqual(result, 2)
        self.assertIn("--send", output.getvalue())
        create_engine.assert_not_called()
        service.assert_not_called()

    def test_uses_production_template_and_only_the_fixed_test_recipient(self):
        service = Mock()
        service.send_rendered_email.return_value.status = "sent"
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            patch(
                "scripts.send_test_digest_email.EmailDeliveryService",
                return_value=service,
            ) as service_constructor,
        ):
            result = send_test_digest_email.main(["--send"])

        self.assertEqual(result, 0)
        service_constructor.assert_called_once()
        self.assertEqual(service_constructor.call_args.kwargs, {"provider": "smtp"})
        self.assertEqual(len(service_constructor.call_args.args), 1)
        service.send_rendered_email.assert_called_once()
        send_call = service.send_rendered_email.call_args.kwargs
        self.assertEqual(
            send_call["recipient_email"],
            send_test_digest_email.TEST_RECIPIENT,
        )
        self.assertEqual(send_call["stream_type"], "weekly_new_conference")
        self.assertTrue(send_call["message"].subject.startswith("[TEST] "))
        self.assertIn("confcal-email-header.png", send_call["message"].html)
        self.assertIn("confcal-logo.svg", send_call["message"].html)
        self.assertIn(
            "International Conference on Applied Machine Learning",
            send_call["message"].html,
        )
        self.assertIn(
            "Symposium on Sustainable Computing",
            send_call["message"].html,
        )


if __name__ == "__main__":
    unittest.main()
