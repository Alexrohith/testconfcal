import os
import signal
import unittest
from unittest.mock import MagicMock, Mock, patch

from scripts import sync_ieee


class SyncIeeeTests(unittest.TestCase):
    def setUp(self):
        self.lock_connection = Mock()
        self.engine = Mock()
        self.engine.connect.return_value = self.lock_connection

    def set_lock_result(self, acquired):
        self.lock_connection.execute.return_value.scalar_one.return_value = acquired

    def test_lock_contention_is_non_success_and_creates_no_sync_run(self):
        self.set_lock_result(False)
        with (
            patch.object(sync_ieee, "_github_run_identity", return_value=(None, None)),
            patch("app.database.engine", self.engine),
            patch.object(sync_ieee, "create_sync_run") as create_run,
            patch.object(sync_ieee, "finish_sync_run") as finish_run,
            patch.object(
                sync_ieee,
                "record_lock_contended_run",
                return_value=56,
            ) as record_contention,
        ):
            result = sync_ieee.sync_once()

        self.assertEqual(result, sync_ieee.LOCK_CONTENDED_EXIT_CODE)
        create_run.assert_not_called()
        finish_run.assert_not_called()
        record_contention.assert_called_once_with(None, None)
        self.lock_connection.close.assert_called_once()

    def test_successful_sync_records_workflow_identity_and_unlocks(self):
        self.set_lock_result(True)
        with (
            patch.dict(
                os.environ,
                {"GITHUB_RUN_ID": "901", "GITHUB_RUN_ATTEMPT": "2"},
            ),
            patch("app.database.engine", self.engine),
            patch.object(sync_ieee, "create_sync_run", return_value=42) as create_run,
            patch.object(sync_ieee, "finish_sync_run") as finish_run,
            patch.object(sync_ieee, "request_headers"),
            patch.object(
                sync_ieee,
                "collect_search_records",
                return_value=({}, ["artificial_intelligence"], 0, []),
            ),
            patch.object(sync_ieee, "detail_settings", return_value=(1, 0.1)),
            patch.object(sync_ieee, "fetch_and_normalize_details", return_value=([], 0, [])),
            patch.object(sync_ieee, "sync", return_value=0) as import_sync,
            patch.object(sync_ieee.requests, "Session"),
        ):
            result = sync_ieee.sync_once()

        self.assertEqual(result, 0)
        create_run.assert_called_once_with(901, 2)
        self.assertEqual(finish_run.call_args.args[0:2], (42, "success"))
        import_sync.assert_called_once()
        self.lock_connection.close.assert_called_once()
        self.assertGreaterEqual(self.lock_connection.execute.call_count, 2)

    def test_failed_unlock_invalidates_connection_before_closing(self):
        self.lock_connection.execute.side_effect = [
            Mock(scalar_one=Mock(return_value=True)),
            RuntimeError("unlock failed"),
        ]
        with (
            patch("app.database.engine", self.engine),
            patch.object(sync_ieee, "create_sync_run", return_value=46),
            patch.object(sync_ieee, "finish_sync_run"),
            patch.object(sync_ieee, "request_headers"),
            patch.object(
                sync_ieee,
                "collect_search_records",
                return_value=({}, [], 0, []),
            ),
            patch.object(sync_ieee, "detail_settings", return_value=(1, 0.1)),
            patch.object(sync_ieee, "fetch_and_normalize_details", return_value=([], 0, [])),
            patch.object(sync_ieee, "sync", return_value=0),
            patch.object(sync_ieee.requests, "Session"),
        ):
            result = sync_ieee.sync_once()

        self.assertEqual(result, 0)
        self.lock_connection.invalidate.assert_called_once()
        self.lock_connection.close.assert_called_once()

    def test_failed_sync_is_recorded_as_failed(self):
        self.set_lock_result(True)
        with (
            patch("app.database.engine", self.engine),
            patch.object(sync_ieee, "create_sync_run", return_value=43),
            patch.object(sync_ieee, "finish_sync_run") as finish_run,
            patch.object(sync_ieee, "request_headers"),
            patch.object(
                sync_ieee,
                "collect_search_records",
                return_value=({}, [], 0, ["robotics"]),
            ),
            patch.object(sync_ieee, "detail_settings", return_value=(1, 0.1)),
            patch.object(sync_ieee, "fetch_and_normalize_details", return_value=([], 0, [])),
            patch.object(sync_ieee.requests, "Session"),
        ):
            result = sync_ieee.sync_once()

        self.assertEqual(result, 1)
        self.assertEqual(finish_run.call_args.args[0:2], (43, "failed"))

    def test_cancelled_sync_is_recorded_as_cancelled_and_returns_signal_code(self):
        self.set_lock_result(True)
        with (
            patch("app.database.engine", self.engine),
            patch.object(sync_ieee, "create_sync_run", return_value=44),
            patch.object(sync_ieee, "finish_sync_run") as finish_run,
            patch.object(sync_ieee, "request_headers"),
            patch.object(
                sync_ieee,
                "collect_search_records",
                side_effect=sync_ieee.SyncCancelled(signal.SIGTERM),
            ),
            patch.object(sync_ieee.requests, "Session"),
        ):
            result = sync_ieee.sync_once()

        self.assertEqual(result, 128 + signal.SIGTERM)
        self.assertEqual(finish_run.call_args.args[0:2], (44, "cancelled"))

    def test_dry_run_is_recorded_as_skipped_not_successful(self):
        self.set_lock_result(True)
        with (
            patch.object(sync_ieee, "_github_run_identity", return_value=(None, None)),
            patch("app.database.engine", self.engine),
            patch.object(sync_ieee, "create_sync_run", return_value=45),
            patch.object(sync_ieee, "finish_sync_run") as finish_run,
            patch.object(sync_ieee, "request_headers"),
            patch.object(
                sync_ieee,
                "collect_search_records",
                return_value=({}, ["robotics"], 0, []),
            ),
            patch.object(sync_ieee, "detail_settings", return_value=(1, 0.1)),
            patch.object(sync_ieee, "fetch_and_normalize_details", return_value=([], 0, [])),
            patch.object(sync_ieee, "sync", return_value=0) as import_sync,
            patch.object(sync_ieee.requests, "Session"),
        ):
            result = sync_ieee.sync_once(dry_run=True)

        self.assertEqual(result, 0)
        self.assertEqual(finish_run.call_args.args[0:2], (45, "skipped"))
        self.assertTrue(import_sync.call_args.kwargs["dry_run"])

    def test_database_sync_run_persists_unique_workflow_correlation(self):
        connection = Mock()
        connection.execute.return_value.scalar_one.return_value = 55
        engine = MagicMock()
        engine.begin.return_value.__enter__.return_value = connection

        with patch("app.database.engine", engine):
            run_id = sync_ieee.create_sync_run(12345, 3)

        self.assertEqual(run_id, 55)
        statement, parameters = connection.execute.call_args.args
        self.assertIn("github_run_id", str(statement))
        self.assertIn("github_run_attempt", str(statement))
        self.assertEqual(parameters["github_run_id"], 12345)
        self.assertEqual(parameters["github_run_attempt"], 3)

    def test_lock_contention_record_is_finished_and_non_successful(self):
        connection = Mock()
        connection.execute.return_value.scalar_one.return_value = 56
        engine = MagicMock()
        engine.begin.return_value.__enter__.return_value = connection

        with patch("app.database.engine", engine):
            run_id = sync_ieee.record_lock_contended_run(12345, 3)

        statement, parameters = connection.execute.call_args.args
        self.assertEqual(run_id, 56)
        self.assertIn("'lock_contended'", str(statement))
        self.assertIn("finished_at", str(statement))
        self.assertEqual(parameters["github_run_id"], 12345)
        self.assertEqual(parameters["github_run_attempt"], 3)

    def test_github_run_identity_must_be_complete_and_positive(self):
        with patch.dict(
            os.environ,
            {"GITHUB_RUN_ID": "12", "GITHUB_RUN_ATTEMPT": "1"},
        ):
            self.assertEqual(sync_ieee._github_run_identity(), (12, 1))

        with patch.dict(os.environ, {"GITHUB_RUN_ID": "12"}, clear=True):
            with self.assertRaises(ValueError):
                sync_ieee._github_run_identity()

    def test_error_summary_excludes_provider_body_keys_and_tokens(self):
        error = sync_ieee.requests.HTTPError(
            "response body contains private@example.test "
            "token=opaque-token re_test_secret"
        )
        error.response = Mock(status_code=503)

        with patch.dict(os.environ, {"IEEE_API_KEY": "ieee-secret"}):
            message = sync_ieee.safe_error_message(error)

        self.assertEqual(message, "HTTPError: http_status=503")
        for sensitive_value in (
            "private@example.test",
            "opaque-token",
            "re_test_secret",
            "ieee-secret",
        ):
            self.assertNotIn(sensitive_value, message)

        with patch.dict(
            os.environ,
            {"GITHUB_RUN_ID": "0", "GITHUB_RUN_ATTEMPT": "1"},
        ):
            with self.assertRaises(ValueError):
                sync_ieee._github_run_identity()


if __name__ == "__main__":
    unittest.main()
