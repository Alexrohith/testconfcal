import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.exc import NoResultFound

from app.models.conference import Conference
from scripts.import_conferences import sync


IEEE_NORMALIZER = run_path(
    str(Path(__file__).resolve().parents[2] / "scripts" / "normalize_ieee.py")
)


class ConferenceUpsertTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Conference.__table__.create(self.engine)
        with self.engine.begin() as connection:
            connection.execute(text("""
                CREATE TABLE categories (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL
                )
            """))
            connection.execute(text("""
                CREATE TABLE conference_categories (
                    conference_id INTEGER NOT NULL,
                    category_id INTEGER NOT NULL,
                    PRIMARY KEY (conference_id, category_id)
                )
            """))
            connection.execute(text(
                "INSERT INTO categories (id, name) VALUES (1, 'ai')"
            ))

    def tearDown(self):
        self.engine.dispose()

    @staticmethod
    def conference(**overrides):
        values = {
            "event_id": 123,
            "title": "Conference",
            "start_date": "2030-06-01",
            "end_date": "2030-06-03",
            "paper_deadline": "2030-04-01",
            "city": "Toronto",
            "region": "Ontario",
            "country": "Canada",
            "venue": "Convention Centre",
            "scope": "Research",
            "about": "Conference description",
            "format": "in-person",
            "is_virtual": False,
            "website": "https://conference.example",
            "event_contact": "contact@example.test",
            "ieee_region": "Region 1",
            "ieee_detail_url": "https://ieee.example/event/123",
            "last_verified": "2026-11-19",
            "categories": [],
        }
        values.update(overrides)
        return values

    def run_sync(self, conference):
        return self.run_sync_records([conference])[:2]

    def run_sync_records(self, conferences):
        stats = {}
        output = io.StringIO()
        with patch("scripts.import_conferences.engine", self.engine):
            with redirect_stdout(output):
                result = sync(conferences, stats_out=stats)
        return result, stats, output.getvalue()

    def database_conference(self, event_id=123):
        with self.engine.connect() as connection:
            row = connection.execute(
                text("SELECT * FROM conferences WHERE source='IEEE' AND event_id=:event_id"),
                {"event_id": event_id},
            ).mappings().one()
            return dict(row)

    def insert_existing(self, **overrides):
        result, stats = self.run_sync(self.conference(**overrides))
        self.assertEqual(result, 0)
        self.assertEqual(stats["inserted"], 1)

    def test_existing_website_is_preserved_when_incoming_value_is_null(self):
        self.insert_existing()
        incoming = self.conference(website=None, last_verified="2026-11-20")

        result, stats = self.run_sync(incoming)

        self.assertEqual(result, 0)
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(stats["unchanged"], 1)
        stored = self.database_conference()
        self.assertEqual(stored["website"], "https://conference.example")
        self.assertEqual(stored["last_verified"], "2026-11-20")

    def test_existing_deadline_is_preserved_when_incoming_value_is_blank(self):
        self.insert_existing()

        result, stats = self.run_sync(self.conference(paper_deadline=" \t "))

        self.assertEqual(result, 0)
        self.assertEqual(stats["unchanged"], 1)
        self.assertEqual(self.database_conference()["paper_deadline"], "2030-04-01")

    def test_existing_city_is_preserved_when_incoming_value_is_whitespace(self):
        self.insert_existing()

        result, stats = self.run_sync(self.conference(city=" \t\n "))

        self.assertEqual(result, 0)
        self.assertEqual(stats["unchanged"], 1)
        self.assertEqual(self.database_conference()["city"], "Toronto")

    def test_existing_virtual_status_is_preserved_when_incoming_value_is_unknown(self):
        self.insert_existing(is_virtual=True)

        result, stats = self.run_sync(self.conference(is_virtual=None))

        self.assertEqual(result, 0)
        self.assertEqual(stats["unchanged"], 1)
        self.assertEqual(self.database_conference()["is_virtual"], 1)

    def test_incoming_nonempty_website_updates_existing_value(self):
        self.insert_existing()

        result, stats = self.run_sync(
            self.conference(website="https://new-conference.example")
        )

        self.assertEqual(result, 0)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(
            self.database_conference()["website"],
            "https://new-conference.example",
        )

    def test_new_conference_inserts_and_adds_categories(self):
        conference = self.conference(event_id=456, categories=["ai"])

        result, stats = self.run_sync(conference)

        self.assertEqual(result, 0)
        self.assertEqual(stats["inserted"], 1)
        self.assertEqual(stats["category_links_added"], 1)
        stored = self.database_conference(event_id=456)
        self.assertEqual(stored["title"], "Conference")
        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(
                    text("SELECT count(*) FROM conference_categories")
                ).scalar_one(),
                1,
            )

    def test_null_required_title_fails_without_overwriting_existing_record(self):
        self.insert_existing()

        result, stats, output = self.run_sync_records([
            self.conference(title=None),
        ])

        self.assertEqual(result, 1)
        self.assertEqual(stats["errors"], 1)
        self.assertIn("field=title", output)
        self.assertEqual(self.database_conference()["title"], "Conference")

    def test_last_verified_change_does_not_count_as_material_update(self):
        self.insert_existing()
        original_updated_at = self.database_conference()["updated_at"]
        incoming = self.conference(last_verified="2026-11-20")

        result, stats = self.run_sync(incoming)

        self.assertEqual(result, 0)
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(stats["unchanged"], 1)
        stored = self.database_conference()
        self.assertEqual(stored["last_verified"], "2026-11-20")
        self.assertEqual(stored["updated_at"], original_updated_at)

    def test_malformed_date_is_rejected_with_field_and_event_id(self):
        result, stats, output = self.run_sync_records([
            self.conference(start_date="2030-02-30"),
        ])

        self.assertEqual(result, 1)
        self.assertEqual(stats["errors"], 1)
        self.assertIn("event_id=123 field=start_date", output)
        self.assertIn("valid ISO date", output)
        with self.assertRaises(NoResultFound):
            self.database_conference()

    def test_non_iso_date_format_is_rejected(self):
        result, stats, output = self.run_sync_records([
            self.conference(end_date="06/03/2030"),
        ])

        self.assertEqual(result, 1)
        self.assertEqual(stats["errors"], 1)
        self.assertIn("field=end_date", output)
        self.assertIn("valid ISO date", output)

    def test_start_date_after_end_date_is_rejected(self):
        result, stats, output = self.run_sync_records([
            self.conference(start_date="2030-06-04"),
        ])

        self.assertEqual(result, 1)
        self.assertEqual(stats["errors"], 1)
        self.assertIn("field=end_date", output)
        self.assertIn("on or after start_date", output)

    def test_malformed_website_is_rejected(self):
        result, stats, output = self.run_sync_records([
            self.conference(website="https:///example.com"),
        ])

        self.assertEqual(result, 1)
        self.assertEqual(stats["errors"], 1)
        self.assertIn("event_id=123 field=website", output)
        self.assertIn("HTTP or HTTPS URL", output)

    def test_missing_optional_website_is_accepted(self):
        conference = self.conference(event_id=789)
        del conference["website"]

        result, stats = self.run_sync(conference)

        self.assertEqual(result, 0)
        self.assertEqual(stats["inserted"], 1)
        self.assertIsNone(self.database_conference(event_id=789)["website"])

    def test_valid_http_and_https_websites_are_stored_without_rewriting(self):
        http_url = "http://conference.example/path"
        https_url = "https://conference.example/path"

        result, stats, _ = self.run_sync_records([
            self.conference(event_id=790, website=http_url),
            self.conference(event_id=791, website=https_url),
        ])

        self.assertEqual(result, 0)
        self.assertEqual(stats["inserted"], 2)
        self.assertEqual(
            self.database_conference(event_id=790)["website"],
            http_url,
        )
        self.assertEqual(
            self.database_conference(event_id=791)["website"],
            https_url,
        )

    def test_normalizer_does_not_rewrite_urls_or_hide_invalid_dates(self):
        normalize_url = IEEE_NORMALIZER["normalize_url"]
        normalize_date = IEEE_NORMALIZER["normalize_date"]

        self.assertEqual(normalize_url("http://conference.example"), "http://conference.example")
        self.assertEqual(normalize_url("conference.example"), "https://conference.example")
        self.assertEqual(normalize_date("2030-02-30"), "2030-02-30")

    def test_database_failure_log_does_not_include_exception_payload(self):
        output = io.StringIO()
        sensitive_error = RuntimeError(
            "private@example.test token=opaque-token re_test_secret"
        )
        with (
            patch("scripts.import_conferences.engine", self.engine),
            patch(
                "scripts.import_conferences.load_categories",
                side_effect=sensitive_error,
            ),
            redirect_stdout(output),
        ):
            result = sync([self.conference()])

        self.assertEqual(result, 1)
        self.assertIn("RuntimeError", output.getvalue())
        self.assertNotIn("private@example.test", output.getvalue())
        self.assertNotIn("opaque-token", output.getvalue())
        self.assertNotIn("re_test_secret", output.getvalue())

    def test_invalid_record_prevents_all_batch_updates(self):
        self.insert_existing()

        result, stats, output = self.run_sync_records([
            self.conference(website="https://updated.example"),
            self.conference(event_id=999, website="https:///example.com"),
        ])

        self.assertEqual(result, 1)
        self.assertEqual(stats["errors"], 1)
        self.assertIn("event_id=999 field=website", output)
        self.assertEqual(
            self.database_conference()["website"],
            "https://conference.example",
        )
        with self.assertRaises(NoResultFound):
            self.database_conference(event_id=999)


if __name__ == "__main__":
    unittest.main()
