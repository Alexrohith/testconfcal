import unittest

from sqlalchemy import DateTime, String, Text, Uuid

from app.database import Base
from app.models.conference import (
    Conference,
    DeadlineReminder,
    EmailDigestDelivery,
    EmailUnsubscribeToken,
    User,
    UserEmailPreference,
    UserNotification,
)


class UserModelMetadataTests(unittest.TestCase):
    def test_user_matches_schema_and_registers_existing_foreign_keys(self):
        user_table = User.__table__
        self.assertIs(User.metadata, Base.metadata)
        self.assertIs(Base.metadata.tables["users"], user_table)
        self.assertEqual(
            user_table.c.keys(),
            ["id", "email", "name", "avatar_url", "created_at"],
        )

        self.assertIsInstance(user_table.c.id.type, Uuid)
        self.assertTrue(user_table.c.id.type.as_uuid)
        self.assertTrue(user_table.c.id.primary_key)
        self.assertFalse(user_table.c.id.nullable)

        self.assertIsInstance(user_table.c.email.type, String)
        self.assertEqual(user_table.c.email.type.length, 255)
        self.assertTrue(user_table.c.email.unique)
        self.assertFalse(user_table.c.email.nullable)

        self.assertIsInstance(user_table.c.name.type, String)
        self.assertEqual(user_table.c.name.type.length, 255)
        self.assertTrue(user_table.c.name.nullable)
        self.assertIsInstance(user_table.c.avatar_url.type, Text)
        self.assertTrue(user_table.c.avatar_url.nullable)

        created_at = user_table.c.created_at
        self.assertIsInstance(created_at.type, DateTime)
        self.assertFalse(created_at.type.timezone)
        self.assertTrue(created_at.nullable)
        self.assertEqual(str(created_at.server_default.arg), "CURRENT_TIMESTAMP")

        existing_models = (
            Conference,
            UserEmailPreference,
            EmailDigestDelivery,
            EmailUnsubscribeToken,
            DeadlineReminder,
            UserNotification,
        )
        expected_columns = {
            "conferences": [
                "id", "source", "event_id", "title", "start_date", "end_date",
                "paper_deadline", "city", "region", "country", "venue", "scope",
                "about", "format", "is_virtual", "website", "event_contact",
                "ieee_region", "ieee_detail_url", "last_verified", "created_at",
                "updated_at",
            ],
            "user_email_preferences": [
                "user_id", "daily_deadline_digest_enabled",
                "weekly_new_conference_digest_enabled", "created_at", "updated_at",
            ],
            "email_digest_deliveries": [
                "id", "user_id", "stream_type", "logical_key", "status",
                "attempt_count", "claim_token", "claimed_at", "claim_expires_at",
                "first_attempt_at", "next_attempt_at", "sent_at",
                "retry_payload_encrypted", "provider_message_id", "last_error_code",
                "last_error_category", "created_at", "updated_at",
            ],
            "email_unsubscribe_tokens": [
                "id", "user_id", "stream_type", "token_hash", "expires_at",
                "revoked_at", "created_at",
            ],
            "deadline_reminders": [
                "id", "user_id", "conference_id", "days_before", "enabled",
                "created_at", "updated_at",
            ],
            "user_notifications": [
                "id", "user_id", "reminder_id", "conference_id",
                "paper_deadline", "created_at", "read_at",
            ],
        }
        for model in existing_models:
            table = Base.metadata.tables[model.__tablename__]
            self.assertIs(table, model.__table__)
            self.assertEqual(table.c.keys(), expected_columns[model.__tablename__])

        user_foreign_keys = [
            foreign_key
            for table in Base.metadata.tables.values()
            for foreign_key in table.foreign_keys
            if foreign_key.target_fullname == "users.id"
        ]
        self.assertEqual(len(user_foreign_keys), 5)
        for foreign_key in user_foreign_keys:
            self.assertIs(foreign_key.column, user_table.c.id)

        for table in Base.metadata.tables.values():
            for foreign_key in table.foreign_keys:
                self.assertIsNotNone(foreign_key.column)


if __name__ == "__main__":
    unittest.main()
