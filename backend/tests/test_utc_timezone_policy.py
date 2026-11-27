import unittest

from sqlalchemy.dialects import postgresql

from app.database import _connect_args_for_database_url
from scripts.import_conferences import SOURCE_FIELDS, upsert_statement


class UtcTimezonePolicyTests(unittest.TestCase):
    def test_postgresql_sessions_are_configured_for_utc(self):
        self.assertEqual(
            _connect_args_for_database_url(
                "postgresql+psycopg://user:password@localhost/confcal"
            ),
            {"options": "-c timezone=UTC"},
        )
        self.assertEqual(
            _connect_args_for_database_url("sqlite:///confcal.db"),
            {},
        )

    def test_postgresql_upsert_assigns_updated_at_in_utc(self):
        values = {field: None for field in SOURCE_FIELDS}
        values.update(source="IEEE", event_id=123, title="Conference")
        compiled = upsert_statement(values, "postgresql").compile(
            dialect=postgresql.dialect(),
        )

        self.assertIn("timezone(", str(compiled))
        self.assertIn("CURRENT_TIMESTAMP", str(compiled))
        self.assertIn("UTC", compiled.params.values())


if __name__ == "__main__":
    unittest.main()
