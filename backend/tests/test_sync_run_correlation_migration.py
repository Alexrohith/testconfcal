import re
import unittest
from pathlib import Path


BACKEND_DIR = Path(__file__).resolve().parents[1]
MIGRATION = (
    BACKEND_DIR / "migrations" / "007_correlate_sync_runs.sql"
).read_text(encoding="utf-8")
ROLLBACK = (
    BACKEND_DIR
    / "migrations"
    / "rollback"
    / "007_correlate_sync_runs.sql"
).read_text(encoding="utf-8")
SCHEMA = (BACKEND_DIR / "schema.sql").read_text(encoding="utf-8")


def compact(sql):
    return re.sub(r"\s+", " ", sql).lower()


class SyncRunCorrelationMigrationTests(unittest.TestCase):
    def test_migration_adds_run_attempt_correlation_and_non_success_states(self):
        sql = compact(MIGRATION)
        self.assertIn("add column if not exists github_run_id bigint", sql)
        self.assertIn("add column if not exists github_run_attempt integer", sql)
        self.assertIn(
            "status in ( 'running', 'success', 'failed', 'cancelled', "
            "'skipped', 'lock_contended' )",
            sql,
        )
        self.assertIn("github_run_id is null and github_run_attempt is null", sql)
        self.assertIn("github_run_id > 0 and github_run_attempt > 0", sql)
        self.assertIn(
            "create unique index if not exists uq_sync_runs_github_run_attempt",
            sql,
        )

    def test_schema_snapshot_matches_migration_correlation(self):
        schema_sql = compact(SCHEMA)
        self.assertIn("github_run_id bigint", schema_sql)
        self.assertIn("github_run_attempt integer", schema_sql)
        self.assertIn(
            "create unique index uq_sync_runs_github_run_attempt",
            schema_sql,
        )
        self.assertIn(
            "status in ( 'running', 'success', 'failed', 'cancelled', "
            "'skipped', 'lock_contended' )",
            schema_sql,
        )

    def test_rollback_maps_nonterminal_new_outcomes_before_restoring_constraint(self):
        rollback_sql = compact(ROLLBACK)
        self.assertIn(
            "where status in ('cancelled', 'skipped', 'lock_contended')",
            rollback_sql,
        )
        self.assertIn("drop column if exists github_run_id", rollback_sql)
        self.assertIn("drop column if exists github_run_attempt", rollback_sql)
        self.assertIn(
            "check (status in ('running', 'success', 'failed'))",
            rollback_sql,
        )


if __name__ == "__main__":
    unittest.main()
