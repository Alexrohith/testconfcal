import re
import unittest
from pathlib import Path


BACKEND_DIR = Path(__file__).resolve().parents[1]
MIGRATION = (BACKEND_DIR / "migrations" / "006_sync_auth_users.sql").read_text(
    encoding="utf-8"
)
SCHEMA = (BACKEND_DIR / "schema.sql").read_text(encoding="utf-8")
ROLLBACK = (
    BACKEND_DIR / "migrations" / "rollback" / "006_sync_auth_users.sql"
).read_text(encoding="utf-8")
EMAIL_INFRASTRUCTURE = (
    BACKEND_DIR / "migrations" / "004_email_digest_infrastructure.sql"
).read_text(encoding="utf-8")
EMAIL_DEFAULTS = (
    BACKEND_DIR / "migrations" / "010_email_digests_default_on.sql"
).read_text(encoding="utf-8")


def compact(sql):
    return re.sub(r"\s+", " ", sql).lower()


class AuthUserProvisioningMigrationTests(unittest.TestCase):
    def test_update_trigger_is_security_definer_with_fixed_search_path(self):
        for source in (MIGRATION, SCHEMA):
            sql = compact(source)
            self.assertIn("security definer set search_path = pg_catalog", sql)
            self.assertIn(
                "after update of email, raw_user_meta_data on auth.users",
                sql,
            )
            self.assertNotIn("after insert or update of email", sql)
            self.assertNotIn("after delete on auth.users", sql)
            self.assertNotIn("delete from public.users", sql)
            revoke_index = sql.index(
                "revoke all on function public.sync_auth_user_to_public_user()"
            )
            trigger_index = sql.index("create trigger auth_users_sync_public_user")
            self.assertGreater(revoke_index, trigger_index)
            self.assertIn(
                "revoke all on function public.sync_auth_user_to_public_user() "
                "from public, anon, authenticated",
                sql,
            )
            self.assertNotIn("revoke all on table public.users", sql)

    def test_schema_and_migration_use_the_same_sync_function(self):
        function_pattern = re.compile(
            r"create or replace function public\.sync_auth_user_to_public_user\(\)"
            r".*?\$function\$;",
            re.IGNORECASE | re.DOTALL,
        )
        migration_function = function_pattern.search(MIGRATION)
        schema_function = function_pattern.search(SCHEMA)
        self.assertIsNotNone(migration_function)
        self.assertIsNotNone(schema_function)
        self.assertEqual(
            compact(migration_function.group()),
            compact(schema_function.group()),
        )

    def test_signup_provisioning_is_preserved_before_sync_trigger_replacement(self):
        sql = compact(MIGRATION)
        provision_trigger_index = sql.index(
            "create trigger auth_users_provision_public_user"
        )
        old_sync_drop_index = sql.index(
            "drop trigger if exists auth_users_sync_public_user"
        )
        update_trigger_index = sql.index(
            "create trigger auth_users_sync_public_user"
        )

        self.assertIn(
            "after insert on auth.users for each row execute function "
            "public.provision_auth_user_to_public_user()",
            sql,
        )
        self.assertLess(provision_trigger_index, old_sync_drop_index)
        self.assertLess(old_sync_drop_index, update_trigger_index)
        self.assertIn(
            "insert into public.users (id, email, name, avatar_url)",
            sql,
        )
        self.assertIn("name = coalesce(public.users.name, excluded.name)", sql)
        self.assertIn(
            "avatar_url = coalesce(public.users.avatar_url, excluded.avatar_url)",
            sql,
        )
        self.assertIn(
            "drop trigger if exists auth_users_delete_public_user on auth.users",
            sql,
        )
        self.assertNotIn("drop trigger if exists users_seed_email_preferences", sql)

    def test_signup_provisioning_function_matches_bootstrap_schema(self):
        function_pattern = re.compile(
            r"create or replace function public\.provision_auth_user_to_public_user\(\)"
            r".*?\$function\$;",
            re.IGNORECASE | re.DOTALL,
        )
        migration_function = function_pattern.search(MIGRATION)
        schema_function = function_pattern.search(SCHEMA)
        self.assertIsNotNone(migration_function)
        self.assertIsNotNone(schema_function)
        self.assertEqual(
            compact(migration_function.group()),
            compact(schema_function.group()),
        )

    def test_signup_provisioning_function_is_restricted_and_uses_fixed_path(self):
        sql = compact(MIGRATION)
        function_pattern = re.compile(
            r"create or replace function public\.provision_auth_user_to_public_user\(\)"
            r".*?\$function\$;",
            re.IGNORECASE | re.DOTALL,
        )
        function = function_pattern.search(MIGRATION)
        self.assertIsNotNone(function)
        self.assertIn(
            "security definer set search_path = pg_catalog",
            compact(function.group()),
        )
        self.assertIn(
            "revoke all on function public.provision_auth_user_to_public_user() "
            "from public, anon, authenticated",
            sql,
        )

    def test_update_sync_maps_auth_profile_safely(self):
        sql = compact(MIGRATION)
        self.assertIn(
            "insert into public.users (id, email, name, avatar_url) "
            "values (new.id, new.email, profile_name, profile_avatar_url)",
            sql,
        )
        self.assertIn("on conflict (id) do update", sql)
        self.assertIn("email = excluded.email", sql)
        self.assertIn(
            "new.raw_user_meta_data is distinct from old.raw_user_meta_data",
            sql,
        )
        self.assertIn("coalesce(excluded.name, public.users.name)", sql)
        self.assertIn(
            "coalesce(excluded.avatar_url, public.users.avatar_url)", sql
        )
        self.assertIn("left(profile_name, 255)", sql)
        self.assertIn("profile_avatar_url !~* '^https://[^[:space:]]+$'", sql)
        self.assertNotIn("delete from public.users", sql)

    def test_missing_optional_profile_fields_do_not_overwrite_existing_values(self):
        sql = compact(MIGRATION)
        self.assertIn("nullif(btrim(new.raw_user_meta_data ->> 'full_name'), '')", sql)
        self.assertIn(
            "coalesce(excluded.name, public.users.name)",
            sql,
        )
        self.assertIn(
            "coalesce(excluded.avatar_url, public.users.avatar_url)",
            sql,
        )

    def test_provisioned_users_receive_email_preferences_with_enabled_defaults(self):
        preferences_sql = compact(EMAIL_INFRASTRUCTURE)
        self.assertIn(
            "after insert on public.users for each row execute function "
            "public.seed_user_email_preferences()",
            preferences_sql,
        )
        self.assertIn(
            "daily_deadline_digest_enabled boolean not null default false",
            preferences_sql,
        )
        self.assertIn(
            "weekly_new_conference_digest_enabled boolean not null default false",
            preferences_sql,
        )
        defaults_sql = compact(EMAIL_DEFAULTS)
        self.assertIn(
            "alter column daily_deadline_digest_enabled set default true",
            defaults_sql,
        )
        self.assertIn(
            "alter column weekly_new_conference_digest_enabled set default true",
            defaults_sql,
        )

    def test_backfill_is_conflict_safe_and_preserves_existing_profiles(self):
        sql = compact(MIGRATION)
        self.assertIn("from auth.users as auth_user", sql)
        self.assertIn(
            "where auth_user.email is not null and btrim(auth_user.email) <> ''",
            sql,
        )
        self.assertIn("on conflict (id) do update", sql)
        self.assertIn("name = coalesce(public.users.name, excluded.name)", sql)
        self.assertIn(
            "avatar_url = coalesce(public.users.avatar_url, excluded.avatar_url)",
            sql,
        )

    def test_missing_email_and_database_errors_are_not_silently_ignored(self):
        sql = compact(MIGRATION)
        self.assertIn(
            "raise exception 'a provisioned confcal user must retain an email address'",
            sql,
        )
        self.assertNotIn("exception when others", sql)
        self.assertTrue(sql.startswith("begin;"))
        self.assertTrue(sql.rstrip().endswith("commit;"))

    def test_migration_preserves_existing_auth_signup_trigger(self):
        sql = compact(MIGRATION)
        self.assertIn("on_auth_user_created", sql)
        self.assertIn("auth_users_provision_public_user", sql)
        self.assertNotIn("handle_new_user", sql)
        self.assertIn(
            "after insert on auth.users for each row execute function "
            "public.provision_auth_user_to_public_user()",
            sql,
        )
        self.assertIn(
            "after insert on public.users for each row execute function "
            "public.seed_user_email_preferences()",
            compact(EMAIL_INFRASTRUCTURE),
        )

    def test_migration_preserves_table_grants_and_limits_function_execute(self):
        sql = compact(MIGRATION)
        self.assertNotIn("revoke all on table public.users", sql)
        self.assertIn(
            "revoke all on function public.sync_auth_user_to_public_user() "
            "from public, anon, authenticated",
            sql,
        )

    def test_rollback_removes_triggers_without_deleting_mirrored_users(self):
        rollback_sql = compact(ROLLBACK)
        self.assertIn("drop trigger if exists auth_users_sync_public_user", rollback_sql)
        self.assertNotIn("auth_users_delete_public_user", rollback_sql)
        self.assertIn(
            "drop function if exists public.sync_auth_user_to_public_user()",
            rollback_sql,
        )
        self.assertNotIn(
            "drop trigger if exists auth_users_provision_public_user",
            rollback_sql,
        )
        self.assertNotIn(
            "drop function if exists public.provision_auth_user_to_public_user()",
            rollback_sql,
        )
        self.assertNotIn("delete from public.users", rollback_sql)
        self.assertNotIn("create trigger auth_users_delete_public_user", rollback_sql)
        self.assertNotIn("revoke all", rollback_sql)


if __name__ == "__main__":
    unittest.main()
