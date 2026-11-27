import concurrent.futures
import hashlib
import logging
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import get_db
from app.email_unsubscribe import (
    UNSUBSCRIBE_TOKEN_PATTERN,
    hash_unsubscribe_token,
    issue_unsubscribe_token,
    process_unsubscribe_token,
    revoke_unsubscribe_token,
)
from app.models.conference import EmailUnsubscribeToken, User, UserEmailPreference
from app.routers.email_unsubscribe import router as email_unsubscribe_router
from app.unsubscribe_logging import UnsubscribeTokenAccessLogFilter


UNSUBSCRIBE_PATH = "/api/email-unsubscribe"


class EmailUnsubscribeTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        User.__table__.create(self.engine)
        UserEmailPreference.__table__.create(self.engine)
        EmailUnsubscribeToken.__table__.create(self.engine)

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
        self.db = Session(self.engine)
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
            ]
        )
        self.db.commit()

        self.app = FastAPI()
        self.app.include_router(email_unsubscribe_router)

        def override_get_db():
            with Session(self.engine) as db:
                yield db

        self.app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.db.close()
        self.engine.dispose()

    def issue_token(
        self,
        stream_type="daily_deadline_digest",
        now=None,
        expires_in=timedelta(days=365),
    ):
        return issue_unsubscribe_token(
            self.db,
            self.user_id,
            stream_type,
            now=now,
            expires_in=expires_in,
        )

    def preferences(self, user_id=None):
        return self.db.get(UserEmailPreference, user_id or self.user_id)

    def test_tokens_are_random_and_only_the_sha256_hash_is_persisted(self):
        issued_at = datetime(2030, 1, 1, tzinfo=timezone.utc)
        first = self.issue_token(
            now=issued_at,
            expires_in=timedelta(days=30),
        )
        second = self.issue_token()

        self.assertNotEqual(first.token, second.token)
        self.assertRegex(first.token, UNSUBSCRIBE_TOKEN_PATTERN)
        self.assertEqual(first.token_hash, hashlib.sha256(first.token.encode()).hexdigest())
        self.assertEqual(hash_unsubscribe_token(first.token), first.token_hash)
        self.assertEqual(first.expires_at, issued_at + timedelta(days=30))
        self.assertNotIn("token", EmailUnsubscribeToken.__table__.columns)
        stored = self.db.query(EmailUnsubscribeToken).filter_by(
            token_hash=first.token_hash,
        ).one()
        self.assertEqual(stored.token_hash, first.token_hash)
        self.assertNotIn(first.token, repr(stored))

    def test_forward_and_rollback_migrations_cover_token_storage(self):
        migrations_directory = Path(__file__).resolve().parents[1] / "migrations"
        migration = (migrations_directory / "005_email_unsubscribe_tokens.sql").read_text(
            encoding="utf-8",
        )
        rollback = (
            migrations_directory
            / "rollback"
            / "005_email_unsubscribe_tokens.sql"
        ).read_text(encoding="utf-8")

        self.assertIn("token_hash VARCHAR(64) NOT NULL", migration)
        self.assertIn("expires_at TIMESTAMPTZ NOT NULL", migration)
        self.assertIn("revoked_at TIMESTAMPTZ", migration)
        self.assertIn("REVOKE ALL ON TABLE public.email_unsubscribe_tokens", migration)
        self.assertNotRegex(migration, r"\btoken\s+VARCHAR")
        self.assertIn("DROP TABLE IF EXISTS public.email_unsubscribe_tokens", rollback)

    def test_daily_unsubscribe_only_disables_daily_preference(self):
        issued = self.issue_token("daily_deadline_digest")

        response = self.client.post(UNSUBSCRIBE_PATH, json={"token": issued.token})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "unsubscribed"})
        self.assertFalse(self.preferences().daily_deadline_digest_enabled)
        self.assertTrue(self.preferences().weekly_new_conference_digest_enabled)

    def test_weekly_unsubscribe_only_disables_weekly_preference(self):
        issued = self.issue_token("weekly_new_conference_digest")

        response = self.client.post(UNSUBSCRIBE_PATH, json={"token": issued.token})

        self.assertEqual(response.json(), {"status": "unsubscribed"})
        self.assertTrue(self.preferences().daily_deadline_digest_enabled)
        self.assertFalse(self.preferences().weekly_new_conference_digest_enabled)

    def test_expired_tokens_do_not_change_preferences(self):
        issued = self.issue_token(
            now=datetime.now(timezone.utc) - timedelta(days=366),
        )

        response = self.client.post(UNSUBSCRIBE_PATH, json={"token": issued.token})

        self.assertEqual(response.json(), {"status": "expired_or_invalid"})
        self.assertTrue(self.preferences().daily_deadline_digest_enabled)
        self.assertTrue(self.preferences().weekly_new_conference_digest_enabled)
        self.assertIsNone(
            self.db.query(EmailUnsubscribeToken)
            .filter_by(token_hash=issued.token_hash)
            .one()
            .revoked_at,
        )

    def test_revoked_tokens_are_invalid_when_stream_is_still_enabled(self):
        issued = self.issue_token()
        self.assertTrue(
            revoke_unsubscribe_token(
                self.db,
                issued.token_hash,
                now=datetime.now(timezone.utc),
            ),
        )

        response = self.client.post(UNSUBSCRIBE_PATH, json={"token": issued.token})

        self.assertEqual(response.json(), {"status": "expired_or_invalid"})
        self.assertTrue(self.preferences().daily_deadline_digest_enabled)

    def test_invalid_payloads_do_not_echo_tokens_or_change_preferences(self):
        invalid_token = "invalid-token"
        for payload in (
            {"token": invalid_token},
            {"token": invalid_token, "user_id": str(self.other_user_id)},
            {"token": None},
            {"email": "user@example.test"},
        ):
            with self.subTest(payload=payload):
                response = self.client.post(UNSUBSCRIBE_PATH, json=payload)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"status": "expired_or_invalid"})
                self.assertNotIn(invalid_token, response.text)

        self.assertTrue(self.preferences().daily_deadline_digest_enabled)
        self.assertTrue(self.preferences(self.other_user_id).daily_deadline_digest_enabled)

    def test_repeated_unsubscribe_is_idempotent_and_reports_already_unsubscribed(self):
        issued = self.issue_token("weekly_new_conference_digest")

        first = self.client.post(UNSUBSCRIBE_PATH, json={"token": issued.token})
        second = self.client.post(UNSUBSCRIBE_PATH, json={"token": issued.token})

        self.assertEqual(first.json(), {"status": "unsubscribed"})
        self.assertEqual(second.json(), {"status": "already_unsubscribed"})
        self.assertTrue(self.preferences().daily_deadline_digest_enabled)
        self.assertFalse(self.preferences().weekly_new_conference_digest_enabled)

    def test_get_does_not_unsubscribe(self):
        issued = self.issue_token()

        response = self.client.get(f"{UNSUBSCRIBE_PATH}?token={issued.token}")

        self.assertEqual(response.status_code, 405)
        self.assertTrue(self.preferences().daily_deadline_digest_enabled)
        self.assertIsNone(
            self.db.query(EmailUnsubscribeToken)
            .filter_by(token_hash=issued.token_hash)
            .one()
            .revoked_at,
        )

    def test_one_click_form_post_unsubscribes_using_query_token(self):
        issued = self.issue_token("weekly_new_conference_digest")

        response = self.client.post(
            f"{UNSUBSCRIBE_PATH}?token={issued.token}",
            content="List-Unsubscribe=One-Click",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

        self.assertEqual(response.json(), {"status": "unsubscribed"})
        self.assertTrue(self.preferences().daily_deadline_digest_enabled)
        self.assertFalse(self.preferences().weekly_new_conference_digest_enabled)

    def test_concurrent_requests_change_only_the_scoped_preference_once(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            database_path = Path(temporary_directory) / "concurrent-unsubscribe.sqlite"
            engine = create_engine(
                URL.create("sqlite", database=str(database_path)),
                connect_args={"check_same_thread": False, "timeout": 10},
            )
            User.__table__.create(engine)
            UserEmailPreference.__table__.create(engine)
            EmailUnsubscribeToken.__table__.create(engine)
            user_id = uuid4()
            with engine.begin() as connection:
                connection.execute(
                    text("INSERT INTO users (id, email) VALUES (:id, :email)"),
                    {"id": user_id.hex, "email": "concurrent@example.test"},
                )
            session_factory = sessionmaker(bind=engine, expire_on_commit=False)
            with session_factory() as db:
                db.add(
                    UserEmailPreference(
                        user_id=user_id,
                        daily_deadline_digest_enabled=True,
                        weekly_new_conference_digest_enabled=True,
                    )
                )
                db.commit()
                issued = issue_unsubscribe_token(
                    db,
                    user_id,
                    "daily_deadline_digest",
                )

            barrier = threading.Barrier(2)

            def unsubscribe():
                with session_factory() as db:
                    barrier.wait()
                    return process_unsubscribe_token(db, issued.token)

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: unsubscribe(), range(2)))

            self.assertCountEqual(
                results,
                ["unsubscribed", "already_unsubscribed"],
            )
            with session_factory() as db:
                preferences = db.get(UserEmailPreference, user_id)
                self.assertFalse(preferences.daily_deadline_digest_enabled)
                self.assertTrue(preferences.weekly_new_conference_digest_enabled)
            engine.dispose()

    def test_access_log_filter_redacts_token_query_values(self):
        token = self.issue_token().token
        for request_path in (
            f"/api/email-unsubscribe?token={token}",
            f"/api/email-unsubscribe?%74oken={token}",
            f"/unrelated/path?%74%6f%6b%65%6e={token}",
            f"/email/unsubscribe?token={token}",
        ):
            with self.subTest(request_path=request_path):
                record = logging.LogRecord(
                    "uvicorn.access",
                    logging.INFO,
                    __file__,
                    1,
                    "%s",
                    (f"POST {request_path} HTTP/1.1",),
                    None,
                )

                self.assertTrue(UnsubscribeTokenAccessLogFilter().filter(record))
                self.assertNotIn(token, record.getMessage())
                self.assertIn("[REDACTED]", record.getMessage())

    def test_access_log_filter_redacts_direct_messages_and_email_values(self):
        token = self.issue_token().token
        message = (
            "request https://confcal.example/other?token="
            f"{token} recipient=private@example.test"
        )
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            message,
            (),
            None,
        )

        UnsubscribeTokenAccessLogFilter().filter(record)

        self.assertNotIn(token, record.getMessage())
        self.assertNotIn("private@example.test", record.getMessage())
        self.assertIn("[REDACTED_EMAIL]", record.getMessage())


if __name__ == "__main__":
    unittest.main()
