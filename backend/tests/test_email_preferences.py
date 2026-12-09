import unittest
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.auth import get_current_user_id
from app.database import get_db
from app.models.conference import User, UserEmailPreference
from app.routers.email_preferences import router as email_preferences_router


class EmailPreferencesApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        User.__table__.create(self.engine)
        UserEmailPreference.__table__.create(self.engine)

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

        self.authenticated_user_id = self.user_id
        self.app = FastAPI()
        self.app.include_router(email_preferences_router)

        def override_get_db():
            with Session(self.engine) as db:
                yield db

        self.app.dependency_overrides[get_db] = override_get_db
        self.app.dependency_overrides[get_current_user_id] = (
            lambda: self.authenticated_user_id
        )
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.engine.dispose()

    def test_default_on_migration_changes_defaults_without_updating_rows(self):
        migration_path = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "010_email_digests_default_on.sql"
        )
        migration = " ".join(
            migration_path.read_text(encoding="utf-8").upper().split()
        )

        self.assertIn(
            "ALTER COLUMN DAILY_DEADLINE_DIGEST_ENABLED SET DEFAULT TRUE",
            migration,
        )
        self.assertIn(
            "ALTER COLUMN WEEKLY_NEW_CONFERENCE_DIGEST_ENABLED SET DEFAULT TRUE",
            migration,
        )
        self.assertNotIn("UPDATE PUBLIC.USER_EMAIL_PREFERENCES", migration)

    def test_unauthenticated_requests_are_rejected(self):
        self.app.dependency_overrides.pop(get_current_user_id)

        response = self.client.get("/api/email-preferences")

        self.assertEqual(response.status_code, 401)

    def test_missing_preferences_are_created_enabled_and_read_is_private(self):
        response = self.client.get("/api/email-preferences")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "daily_deadline_digest_enabled": True,
                "weekly_new_conference_digest_enabled": True,
            },
        )
        self.assertEqual(
            set(response.json()),
            {
                "daily_deadline_digest_enabled",
                "weekly_new_conference_digest_enabled",
            },
        )

    def test_authenticated_user_can_update_preferences_independently(self):
        daily_response = self.client.patch(
            "/api/email-preferences",
            json={"daily_deadline_digest_enabled": True},
        )
        weekly_response = self.client.patch(
            "/api/email-preferences",
            json={"weekly_new_conference_digest_enabled": True},
        )

        self.assertEqual(daily_response.status_code, 200)
        self.assertEqual(
            daily_response.json(),
            {
                "daily_deadline_digest_enabled": True,
                "weekly_new_conference_digest_enabled": True,
            },
        )
        self.assertEqual(
            weekly_response.json(),
            {
                "daily_deadline_digest_enabled": True,
                "weekly_new_conference_digest_enabled": True,
            },
        )

    def test_users_cannot_read_or_change_each_others_preferences(self):
        self.client.patch(
            "/api/email-preferences",
            json={"daily_deadline_digest_enabled": True},
        )
        self.authenticated_user_id = self.other_user_id

        other_preferences = self.client.get("/api/email-preferences").json()
        rejected_update = self.client.patch(
            "/api/email-preferences",
            json={
                "weekly_new_conference_digest_enabled": True,
                "user_id": str(self.user_id),
            },
        )

        self.assertEqual(
            other_preferences,
            {
                "daily_deadline_digest_enabled": True,
                "weekly_new_conference_digest_enabled": True,
            },
        )
        self.assertEqual(rejected_update.status_code, 422)
        with Session(self.engine) as db:
            first_user_preferences = db.get(UserEmailPreference, self.user_id)
            self.assertTrue(first_user_preferences.daily_deadline_digest_enabled)
            self.assertTrue(first_user_preferences.weekly_new_conference_digest_enabled)

    def test_invalid_payloads_are_rejected_without_changing_preferences(self):
        invalid_payloads = (
            {},
            {"daily_deadline_digest_enabled": None},
            {"daily_deadline_digest_enabled": "true"},
            {"daily_deadline_digest_enabled": True, "unexpected": False},
        )

        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                response = self.client.patch("/api/email-preferences", json=payload)
                self.assertEqual(response.status_code, 422)

        with Session(self.engine) as db:
            preferences = db.get(UserEmailPreference, self.user_id)
            self.assertIsNone(preferences)


if __name__ == "__main__":
    unittest.main()


