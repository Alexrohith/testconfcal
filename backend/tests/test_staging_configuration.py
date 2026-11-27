import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from app.auth import _supabase_configuration
from app.config import (
    APPROVED_STAGING_PROJECT_REF,
    get_setting,
    load_runtime_config,
)
from scripts.check_database import (
    inspect_connection,
    main as check_database_main,
    sanitize_driver_error,
)


def write_staging_config(
    backend_dir: Path,
    database_url: str | None = None,
    project_ref: str = APPROVED_STAGING_PROJECT_REF,
) -> None:
    values = {
        "CONFCAL_STAGING_PROJECT_REF": project_ref,
        "DATABASE_URL": database_url
        or (
            "postgresql+psycopg://postgres:fake-password@"
            f"db.{project_ref}.supabase.co:5432/postgres"
        ),
        "SUPABASE_URL": f"https://{project_ref}.supabase.co",
        "SUPABASE_ANON_KEY": "fake-staging-anon-key",
        "FRONTEND_URL": "http://localhost:3000",
    }
    (backend_dir / ".env.staging").write_text(
        "\n".join(f"{key}={value}" for key, value in values.items()),
        encoding="utf-8",
    )


class StagingConfigurationTests(unittest.TestCase):
    def test_driver_error_classification_is_sanitized(self):
        class DriverOperationalError(Exception):
            def __init__(self, message: str, sqlstate: str | None = None):
                super().__init__(message)
                self.sqlstate = sqlstate

        cases = (
            (
                "password authentication failed for user secret-user; password secret",
                "28P01",
                "Authentication failed for the configured database.",
            ),
            (
                "could not translate host name 'secret-host' to address",
                None,
                "DNS resolution failed for the configured database host.",
            ),
            (
                "connection attempt timed out for secret-host",
                None,
                "The database connection timed out.",
            ),
            (
                "SSL certificate verify failed for secret-host",
                None,
                "SSL negotiation or certificate validation failed.",
            ),
            (
                "connection refused at secret-host",
                None,
                "The database host refused the connection.",
            ),
        )

        for driver_message, sqlstate, expected_cause in cases:
            with self.subTest(expected_cause=expected_cause):
                error = DriverOperationalError(driver_message, sqlstate)

                error_type, sanitized_message = sanitize_driver_error(error)

                self.assertEqual(error_type, "DriverOperationalError")
                self.assertEqual(sanitized_message, expected_cause)
                self.assertNotIn("secret", sanitized_message)

    def test_staging_loads_only_staging_file_values(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend_dir = Path(temporary_directory)
            write_staging_config(backend_dir)
            process_environment = {
                "CONFCAL_ENV": "staging",
                "DATABASE_URL": "postgresql://production.invalid/database",
                "SUPABASE_URL": "https://production.supabase.co",
            }

            config = load_runtime_config(backend_dir, process_environment)

            self.assertIn(
                f"@db.{APPROVED_STAGING_PROJECT_REF}.supabase.co",
                config["DATABASE_URL"],
            )
            self.assertEqual(
                config["SUPABASE_URL"],
                f"https://{APPROVED_STAGING_PROJECT_REF}.supabase.co",
            )

    def test_missing_staging_database_url_does_not_fall_back_to_process_env(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend_dir = Path(temporary_directory)
            (backend_dir / ".env.staging").write_text(
                f"CONFCAL_STAGING_PROJECT_REF={APPROVED_STAGING_PROJECT_REF}\n"
                f"SUPABASE_URL=https://{APPROVED_STAGING_PROJECT_REF}.supabase.co\n"
                "SUPABASE_ANON_KEY=fake-staging-anon-key\n"
                "FRONTEND_URL=http://localhost:3000\n",
                encoding="utf-8",
            )
            process_environment = {
                "CONFCAL_ENV": "staging",
                "DATABASE_URL": "postgresql://production.invalid/database",
            }

            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL"):
                load_runtime_config(backend_dir, process_environment)

    def test_staging_rejects_database_url_for_another_project(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend_dir = Path(temporary_directory)
            write_staging_config(
                backend_dir,
                "postgresql://postgres:fake-password@db.other123.supabase.co:5432/postgres",
            )

            with self.assertRaisesRegex(RuntimeError, "does not match"):
                load_runtime_config(
                    backend_dir,
                    {"CONFCAL_ENV": "staging"},
                )

    def test_staging_rejects_unapproved_project_reference(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend_dir = Path(temporary_directory)
            write_staging_config(backend_dir, project_ref="wrong123")

            with self.assertRaisesRegex(RuntimeError, "approved project"):
                load_runtime_config(
                    backend_dir,
                    {"CONFCAL_ENV": "staging"},
                )

    def test_staging_settings_ignore_production_process_secrets(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend_dir = Path(temporary_directory)
            write_staging_config(backend_dir)
            with (backend_dir / ".env.staging").open("a", encoding="utf-8") as config_file:
                config_file.write(
                    "\nRESEND_API_KEY=staging-mail-key\n"
                    "IEEE_API_KEY=staging-ieee-key\n"
                )

            with patch("app.config.BACKEND_DIR", backend_dir):
                with patch.dict(
                    os.environ,
                    {
                        "CONFCAL_ENV": "staging",
                        "RESEND_API_KEY": "production-mail-key",
                        "IEEE_API_KEY": "production-ieee-key",
                    },
                    clear=True,
                ):
                    self.assertEqual(get_setting("RESEND_API_KEY"), "staging-mail-key")
                    self.assertEqual(get_setting("IEEE_API_KEY"), "staging-ieee-key")

    def test_missing_staging_file_fails_instead_of_loading_production_file(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            with self.assertRaisesRegex(RuntimeError, r"\.env\.staging"):
                load_runtime_config(
                    Path(temporary_directory),
                    {
                        "CONFCAL_ENV": "staging",
                        "DATABASE_URL": "postgresql://production.invalid/database",
                    },
                )

    def test_production_mode_keeps_existing_dotenv_and_environment_behavior(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend_dir = Path(temporary_directory)
            with patch.dict(
                os.environ,
                {"CONFCAL_ENV": "production", "DATABASE_URL": "production-url"},
                clear=True,
            ):
                with patch("app.config.load_dotenv") as load_dotenv:
                    config = load_runtime_config(backend_dir)

                load_dotenv.assert_called_once_with(backend_dir / ".env")
                self.assertIs(config, os.environ)
                self.assertEqual(config["DATABASE_URL"], "production-url")

    def test_staging_auth_uses_only_staging_supabase_settings(self):
        with patch.dict(os.environ, {"CONFCAL_ENV": "staging"}, clear=True):
            with patch(
                "app.auth.load_runtime_config",
                return_value={
                    "SUPABASE_URL": (
                        f"https://{APPROVED_STAGING_PROJECT_REF}.supabase.co"
                    ),
                    "SUPABASE_ANON_KEY": "fake-staging-anon-key",
                },
            ):
                with patch("app.auth.load_dotenv") as load_dotenv:
                    configuration = _supabase_configuration()

        self.assertEqual(
            configuration,
            (
                f"https://{APPROVED_STAGING_PROJECT_REF}.supabase.co",
                "fake-staging-anon-key",
            ),
        )
        load_dotenv.assert_not_called()

    def test_connectivity_check_runs_only_a_read_only_utc_query(self):
        result = Mock()
        result.one.return_value = ("confcal_staging", "UTC")
        connection = Mock()
        connection.execute.return_value = result
        engine = Mock()
        connection_context = MagicMock()
        connection_context.__enter__.return_value = connection
        engine.connect.return_value = connection_context

        self.assertEqual(
            inspect_connection(engine),
            ("confcal_staging", "UTC"),
        )
        statement = connection.execute.call_args.args[0]
        self.assertEqual(
            str(statement),
            "SELECT current_database(), current_setting('TimeZone')",
        )
        self.assertFalse(
            any(
                token in str(statement).upper()
                for token in ("INSERT", "UPDATE", "DELETE")
            )
        )
        connection.execute.assert_called_once()

    def test_connectivity_check_refuses_non_staging_mode(self):
        output = StringIO()
        with patch.dict(os.environ, {}, clear=True):
            with redirect_stdout(output):
                result = check_database_main()

        self.assertEqual(result, 2)
        self.assertIn("CONFCAL_ENV=staging", output.getvalue())


if __name__ == "__main__":
    unittest.main()
