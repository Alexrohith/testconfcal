import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.review_conference_duplicates import (
    COMPANION,
    EXACT,
    STRONG,
    WEAK,
    analyze_records,
    render_csv,
    render_report,
    validate_output_paths,
)


class ConferenceDuplicateReviewTests(unittest.TestCase):
    @staticmethod
    def conference(**overrides):
        record = {
            "id": None,
            "source": "IEEE",
            "event_id": 101,
            "title": "2026 IEEE Symposium on Reliable Distributed Systems",
            "start_date": "2026-06-10",
            "end_date": "2026-06-12",
            "country": "Canada",
            "city": "Toronto",
            "website": "https://conference.example/",
        }
        record.update(overrides)
        return record

    def test_exact_title_year_and_corroborating_data_are_exact_candidate(self):
        records = [
            self.conference(event_id=101),
            self.conference(event_id=202, website="http://www.conference.example"),
        ]

        candidates = analyze_records(records)["candidates"]

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["classification"], EXACT)
        self.assertIn("exact normalized title", candidates[0]["matching_signals"])
        self.assertIn("same normalized website", candidates[0]["matching_signals"])

    def test_similar_titles_same_year_and_location_are_strong_candidates(self):
        records = [
            self.conference(event_id=101),
            self.conference(
                event_id=202,
                title="2026 IEEE Symposium on Advanced Reliable Distributed Systems",
                start_date="2026-06-20",
                end_date="2026-06-22",
                website="https://another-conference.example",
            ),
        ]

        candidates = analyze_records(records)["candidates"]

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["classification"], STRONG)
        self.assertIn("matching country and city", candidates[0]["matching_signals"])
        self.assertIn("start dates within 30 days", candidates[0]["matching_signals"])

    def test_same_title_in_different_years_is_not_a_title_duplicate(self):
        records = [
            self.conference(event_id=101),
            self.conference(
                event_id=202,
                start_date="2027-06-10",
                end_date="2027-06-12",
            ),
        ]

        self.assertEqual(analyze_records(records)["candidates"], [])

    def test_title_year_conflict_does_not_create_cross_edition_candidate(self):
        records = [
            self.conference(
                event_id=101,
                title="2027 IEEE Conference on Reliable Systems",
                start_date="2027-06-10",
                end_date="2027-06-12",
            ),
            self.conference(
                event_id=202,
                title="2026 IEEE Conference on Reliable Systems",
                start_date="2027-06-10",
                end_date="2027-06-12",
            ),
        ]

        audit = analyze_records(records)

        self.assertEqual(audit["candidates"], [])
        self.assertEqual(audit["title_year_conflict_count"], 1)

    def test_workshop_variant_is_classified_as_likely_companion(self):
        records = [
            self.conference(event_id=101),
            self.conference(
                event_id=202,
                title="2026 IEEE Symposium on Reliable Distributed Systems Workshops",
                website="https://workshops.example",
            ),
        ]

        candidates = analyze_records(records)["candidates"]

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["classification"], COMPANION)
        self.assertIn("distinct event", candidates[0]["reason"])

    def test_same_website_with_unrelated_titles_is_weak_candidate(self):
        records = [
            self.conference(title="2026 International Symposium on Marine Biology"),
            self.conference(
                event_id=202,
                title="2026 Workshop on Numerical Music Theory",
            ),
        ]

        candidates = analyze_records(records)["candidates"]

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["classification"], WEAK)
        self.assertIn("same normalized website", candidates[0]["matching_signals"])
        self.assertIn("unrelated", candidates[0]["reason"])

    def test_matching_source_event_key_is_a_signal_not_an_automatic_merge(self):
        records = [
            self.conference(event_id=101),
            self.conference(
                event_id=101,
                title="A conflicting title",
                website="https://different.example",
            ),
        ]

        candidates = analyze_records(records)["candidates"]

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["classification"], STRONG)
        self.assertIn("matching source/event ID", candidates[0]["matching_signals"])

    def test_different_event_ids_alone_do_not_create_candidates(self):
        records = [
            self.conference(
                title="2026 International Symposium on Marine Biology",
                website="https://marine.example",
                city="Vancouver",
            ),
            self.conference(
                event_id=202,
                title="2026 Workshop on Numerical Music Theory",
                website="https://music.example",
                city="Montreal",
            ),
        ]

        self.assertEqual(analyze_records(records)["candidates"], [])

    def test_missing_titles_and_dates_are_reported_without_false_matches(self):
        records = [
            self.conference(event_id=101, title=None, start_date=None, website=None),
            self.conference(event_id=202, title="", start_date="", website=None),
        ]

        audit = analyze_records(records)

        self.assertEqual(audit["missing_title_count"], 2)
        self.assertEqual(audit["missing_start_date_count"], 2)
        self.assertEqual(audit["candidates"], [])

    def test_text_and_csv_reports_are_deterministic(self):
        records = [
            self.conference(event_id=101),
            self.conference(event_id=202),
            self.conference(
                event_id=303,
                title="2026 IEEE Symposium on Reliable Distributed Systems Workshops",
                website="https://workshops.example",
            ),
        ]
        first_audit = analyze_records(records)
        second_audit = analyze_records(records)

        self.assertEqual(
            render_report(first_audit, "dataset.json"),
            render_report(second_audit, "dataset.json"),
        )
        self.assertEqual(render_csv(first_audit), render_csv(second_audit))

    def test_report_outputs_cannot_overwrite_input_or_each_other(self):
        with TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.json"
            report_path = Path(directory) / "report.txt"

            with self.assertRaises(ValueError):
                validate_output_paths(input_path, input_path)
            with self.assertRaises(ValueError):
                validate_output_paths(input_path, report_path, report_path)


if __name__ == "__main__":
    unittest.main()
