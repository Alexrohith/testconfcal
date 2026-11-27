import unittest
from uuid import uuid4

from app.staging_worker_safety import require_staging_worker_scope
from integration_tests.test_staging_workers import (
    EXPECTED_STAGING_PROJECT_REF,
    parse_disposable_recipient_ids,
    require_staging_worker_config,
)


def staging_config(project_ref=EXPECTED_STAGING_PROJECT_REF):
    return {
        "CONFCAL_STAGING_PROJECT_REF": project_ref,
        "DATABASE_URL": (
            "postgresql://postgres."
            f"{project_ref}@aws-0-region.pooler.supabase.com:5432/confcal_staging"
        ),
        "SUPABASE_URL": f"https://{project_ref}.supabase.co",
    }


class StagingWorkerSafetyTests(unittest.TestCase):
    def test_project_guard_requires_explicit_staging_mode(self):
        loader_called = False

        def loader():
            nonlocal loader_called
            loader_called = True
            return staging_config()

        with self.assertRaisesRegex(RuntimeError, "CONFCAL_ENV=staging"):
            require_staging_worker_config(
                environ={"CONFCAL_ENV": "production"},
                config_loader=loader,
            )
        self.assertFalse(loader_called)

    def test_project_guard_pins_both_staging_urls(self):
        config = staging_config()
        self.assertIs(
            require_staging_worker_config(
                environ={"CONFCAL_ENV": "staging"},
                config_loader=lambda: config,
            ),
            config,
        )

        with self.assertRaisesRegex(RuntimeError, "approved project"):
            require_staging_worker_config(
                environ={"CONFCAL_ENV": "staging"},
                config_loader=lambda: staging_config("wrongprojectref"),
            )

    def test_project_guard_rejects_non_project_supabase_url(self):
        config = staging_config()
        config["SUPABASE_URL"] = (
            "https://wrongprojectref.supabase.co"
        )
        with self.assertRaises(RuntimeError):
            require_staging_worker_config(
                environ={"CONFCAL_ENV": "staging"},
                config_loader=lambda: config,
            )

    def test_project_guard_rejects_wrong_database_host_even_if_username_matches(self):
        config = staging_config()
        config["DATABASE_URL"] = (
            "postgresql://postgres."
            f"{EXPECTED_STAGING_PROJECT_REF}@db.wrongprojectref.supabase.co:5432/"
            "postgres"
        )
        with self.assertRaisesRegex(RuntimeError, "approved project"):
            require_staging_worker_config(
                environ={"CONFCAL_ENV": "staging"},
                config_loader=lambda: config,
            )

    def test_recipient_allowlist_is_required_and_parsed_without_echoing(self):
        first_id = uuid4()
        second_id = uuid4()
        parsed = parse_disposable_recipient_ids(
            f"{first_id},{second_id}"
        )
        self.assertEqual(parsed, frozenset({first_id, second_id}))

        for value in (None, "", "not-a-uuid"):
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError):
                    parse_disposable_recipient_ids(value)

    def test_staging_worker_requires_scopes_and_marked_fake_transport(self):
        recipient_id = uuid4()
        fake_service = type(
            "FakeService",
            (),
            {"is_staging_test_transport": True},
        )()
        staging = {"CONFCAL_ENV": "staging"}

        with self.assertRaisesRegex(RuntimeError, "recipient IDs"):
            require_staging_worker_scope(
                worker="daily",
                recipient_user_ids=None,
                email_service=fake_service,
                environ=staging,
            )

        with self.assertRaisesRegex(RuntimeError, "fake email transport"):
            require_staging_worker_scope(
                worker="weekly",
                recipient_user_ids={recipient_id},
                email_service=object(),
                environ=staging,
            )

        with self.assertRaisesRegex(RuntimeError, "delivery IDs"):
            require_staging_worker_scope(
                worker="retry",
                recipient_user_ids={recipient_id},
                delivery_ids=None,
                email_service=fake_service,
                environ=staging,
            )

        require_staging_worker_scope(
            worker="retry",
            recipient_user_ids={recipient_id},
            delivery_ids={1},
            email_service=fake_service,
            environ=staging,
        )

    def test_production_worker_scope_defaults_remain_unrestricted(self):
        require_staging_worker_scope(
            worker="retry",
            recipient_user_ids=None,
            delivery_ids=None,
            email_service=None,
            environ={"CONFCAL_ENV": "production"},
        )


if __name__ == "__main__":
    unittest.main()
