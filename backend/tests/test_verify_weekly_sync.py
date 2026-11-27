import contextlib
import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from scripts import verify_weekly_sync
from scripts.verify_weekly_sync import (
    WeeklySyncGateError,
    verify_latest_sync_run,
)


class VerifyWeeklySyncTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2030, 1, 10, 12, 0, tzinfo=timezone.utc)

    def run_record(
        self,
        run_id,
        event="schedule",
        status="completed",
        conclusion="success",
        started_at=None,
        run_attempt=1,
    ):
        started_at = started_at or self.now - timedelta(hours=2)
        return {
            "id": run_id,
            "event": event,
            "status": status,
            "conclusion": conclusion,
            "created_at": started_at.isoformat(),
            "run_started_at": started_at.isoformat(),
            "run_attempt": run_attempt,
        }

    def test_accepts_recent_successful_scheduled_sync(self):
        result = verify_latest_sync_run(
            {"workflow_runs": [self.run_record(123)]},
            now=self.now,
        )

        self.assertEqual(result, (123, 1))

    def test_newer_manual_failure_blocks_older_scheduled_success(self):
        payload = {
            "workflow_runs": [
                self.run_record(123),
                self.run_record(
                    456,
                    event="workflow_dispatch",
                    status="completed",
                    conclusion="failure",
                    started_at=self.now - timedelta(hours=1),
                ),
            ]
        }

        with self.assertRaises(WeeklySyncGateError):
            verify_latest_sync_run(payload, now=self.now)

    def test_cancelled_and_skipped_runs_never_authorize_digest(self):
        for conclusion in ("cancelled", "skipped", "failure"):
            with self.subTest(conclusion=conclusion):
                payload = {
                    "workflow_runs": [
                        self.run_record(
                            456,
                            event="workflow_dispatch",
                            status="completed",
                            conclusion=conclusion,
                        ),
                        self.run_record(123),
                    ]
                }
                with self.assertRaises(WeeklySyncGateError):
                    verify_latest_sync_run(payload, now=self.now)

    def test_newer_queued_manual_run_blocks_scheduled_success(self):
        payload = {
            "workflow_runs": [
                self.run_record(123),
                self.run_record(
                    456,
                    event="workflow_dispatch",
                    status="queued",
                    conclusion=None,
                    started_at=self.now - timedelta(minutes=1),
                ),
            ]
        }

        with self.assertRaises(WeeklySyncGateError):
            verify_latest_sync_run(payload, now=self.now)

    def test_rerun_attempt_is_ordered_by_attempt_start_and_returned(self):
        original_start = self.now - timedelta(days=4)
        rerun_start = self.now - timedelta(hours=1)
        payload = {
            "workflow_runs": [
                self.run_record(
                    123,
                    started_at=original_start,
                    run_attempt=1,
                ),
                self.run_record(
                    123,
                    started_at=rerun_start,
                    run_attempt=2,
                ),
            ]
        }

        self.assertEqual(
            verify_latest_sync_run(payload, now=self.now),
            (123, 2),
        )

    def test_stale_success_and_success_without_a_database_correlation_are_rejected(self):
        stale = {
            "workflow_runs": [
                self.run_record(
                    123,
                    started_at=self.now - timedelta(hours=72, seconds=1),
                )
            ]
        }
        unrelated_event = {
            "workflow_runs": [
                self.run_record(123, event="push"),
            ]
        }

        with self.assertRaises(WeeklySyncGateError):
            verify_latest_sync_run(stale, now=self.now)
        with self.assertRaises(WeeklySyncGateError):
            verify_latest_sync_run(unrelated_event, now=self.now)

    def test_exact_72_hour_boundary_is_accepted(self):
        payload = {
            "workflow_runs": [
                self.run_record(
                    123,
                    started_at=self.now - timedelta(hours=72),
                )
            ]
        }

        self.assertEqual(
            verify_latest_sync_run(payload, now=self.now),
            (123, 1),
        )

    def test_gate_error_log_does_not_reflect_untrusted_run_fields(self):
        malicious_conclusion = "token=opaque private@example.test"
        payload = {
            "workflow_runs": [
                self.run_record(123, conclusion=malicious_conclusion),
            ]
        }
        error_output = io.StringIO()
        with (
            patch.object(
                verify_weekly_sync.sys,
                "stdin",
                io.StringIO(json.dumps(payload)),
            ),
            contextlib.redirect_stderr(error_output),
        ):
            result = verify_weekly_sync.main()

        self.assertEqual(result, 1)
        self.assertIn("error_category=WeeklySyncGateError", error_output.getvalue())
        self.assertNotIn("opaque", error_output.getvalue())
        self.assertNotIn("private@example.test", error_output.getvalue())


if __name__ == "__main__":
    unittest.main()
