import hmac
import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import requests
from dotenv import dotenv_values
from sqlalchemy import Uuid, bindparam, create_engine, text
from sqlalchemy.engine import make_url


USER_A_TOKEN_ENV = "CONFCAL_STAGING_TEST_USER_A_ACCESS_TOKEN"
USER_B_TOKEN_ENV = "CONFCAL_STAGING_TEST_USER_B_ACCESS_TOKEN"


def _load_staging_config():
    environment_ok = (
        os.environ.get("CONFCAL_ENV", "").strip().lower() == "staging"
    )
    try:
        staging_values = dotenv_values(
            Path(__file__).resolve().parents[1] / ".env.staging",
            interpolate=False,
        )
    except Exception:
        staging_values = {}
    project_ref = (staging_values.get("CONFCAL_STAGING_PROJECT_REF") or "").strip().lower()
    database_value = staging_values.get("DATABASE_URL") or ""
    supabase_value = staging_values.get("SUPABASE_URL") or ""

    try:
        parsed_database_url = make_url(database_value)
    except Exception:
        parsed_database_url = None

    database_backend_ok = (
        parsed_database_url is not None
        and parsed_database_url.get_backend_name() == "postgresql"
        and bool(parsed_database_url.host)
    )
    database_parts = []
    if parsed_database_url is not None:
        database_parts = re.split(
            r"[^a-z0-9]+",
            f"{parsed_database_url.host or ''}."
            f"{parsed_database_url.username or ''}".lower(),
        )
    database_project_ok = bool(project_ref) and project_ref in database_parts

    try:
        supabase_url = urlsplit(supabase_value)
        supabase_project_ok = (
            supabase_url.scheme == "https"
            and supabase_url.hostname is not None
            and supabase_url.hostname.split(".")[0].lower() == project_ref
            and supabase_url.path in ("", "/")
            and not supabase_url.query
            and not supabase_url.fragment
        )
    except ValueError:
        supabase_project_ok = False

    checks = (
        ("CONFCAL_ENV validation", environment_ok),
        ("Database URL project-reference validation", database_project_ok),
        ("Supabase URL project-reference validation", supabase_project_ok),
        ("Database backend validation", database_backend_ok),
    )
    for name, passed in checks:
        print(f"{name}: {'PASS' if passed else 'FAIL'}")

    if not all(passed for _, passed in checks):
        raise RuntimeError

    from app.config import load_runtime_config

    try:
        config = load_runtime_config()
    except Exception:
        print("Staging configuration loader: FAIL")
        raise RuntimeError from None

    print("Staging configuration loader: PASS")
    return config, make_url(config["DATABASE_URL"])


def _resolve_user_id(supabase_url: str, anon_key: str, token: str) -> UUID | None:
    response = None
    try:
        response = requests.get(
            f"{supabase_url.rstrip('/')}/auth/v1/user",
            headers={
                "apikey": anon_key,
                "Authorization": f"Bearer {token}",
            },
            allow_redirects=False,
            timeout=8,
        )
        if response.status_code != 200:
            return None
        user_id = response.json().get("id")
        return UUID(user_id)
    except Exception:
        return None
    finally:
        if response is not None:
            response.close()


def _display_boolean(value) -> str:
    if value is True:
        return "True"
    if value is False:
        return "False"
    return "UNVERIFIED"


def _read_only_audit(database_url, user_ids: tuple[UUID, UUID]) -> dict:
    engine = create_engine(
        database_url,
        pool_pre_ping=True,
        connect_args={
            "options": "-c timezone=UTC -c default_transaction_read_only=on"
        },
    )
    results = {}

    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                read_only = connection.exec_driver_sql(
                    "SHOW transaction_read_only"
                ).scalar_one()
                if str(read_only).lower() not in ("on", "true", "1"):
                    raise RuntimeError

                results["conference_count"] = connection.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM public.conferences
                        WHERE source = 'confcal_staging_api_test'
                        """
                    )
                ).scalar_one()
                results["saved_association_count"] = connection.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM public.saved_conferences AS saved
                        JOIN public.conferences AS conference
                          ON conference.id = saved.conference_id
                        WHERE conference.source = 'confcal_staging_api_test'
                        """
                    )
                ).scalar_one()
                results["token_count_today"] = connection.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM public.email_unsubscribe_tokens
                        WHERE created_at >= date_trunc('day', CURRENT_TIMESTAMP)
                        """
                    )
                ).scalar_one()

                token_count_for_users = text(
                    """
                    SELECT count(*)
                    FROM public.email_unsubscribe_tokens
                    WHERE user_id IN :user_ids
                      AND created_at >= date_trunc('day', CURRENT_TIMESTAMP)
                    """
                ).bindparams(
                    bindparam(
                        "user_ids",
                        expanding=True,
                        type_=Uuid(as_uuid=True),
                    )
                )
                results["token_count_today_for_test_users"] = connection.execute(
                    token_count_for_users,
                    {"user_ids": user_ids},
                ).scalar_one()
                results["user_count_today"] = connection.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM public.users
                        WHERE created_at >=
                            (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date
                        """
                    )
                ).scalar_one()

                preference_updates_today = text(
                    """
                    SELECT count(*)
                    FROM public.user_email_preferences
                    WHERE user_id IN :user_ids
                      AND updated_at >= date_trunc('day', CURRENT_TIMESTAMP)
                    """
                ).bindparams(
                    bindparam(
                        "user_ids",
                        expanding=True,
                        type_=Uuid(as_uuid=True),
                    )
                )
                results["preference_updates_today_for_test_users"] = (
                    connection.execute(
                        preference_updates_today,
                        {"user_ids": user_ids},
                    ).scalar_one()
                )

                user_query = text(
                    """
                    SELECT
                        public_user.created_at >=
                            (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date
                            AS created_today,
                        preference.daily_deadline_digest_enabled,
                        preference.weekly_new_conference_digest_enabled
                    FROM public.users AS public_user
                    LEFT JOIN public.user_email_preferences AS preference
                      ON preference.user_id = public_user.id
                    WHERE public_user.id = :user_id
                    """
                ).bindparams(bindparam("user_id", type_=Uuid(as_uuid=True)))
                user_results = []
                for user_id in user_ids:
                    row = connection.execute(
                        user_query,
                        {"user_id": user_id},
                    ).mappings().one_or_none()
                    user_results.append(None if row is None else dict(row))
                results["test_users"] = user_results

                transaction.rollback()
            except BaseException:
                if transaction.is_active:
                    transaction.rollback()
                raise
    finally:
        engine.dispose()

    return results


def main() -> int:
    try:
        config, database_url = _load_staging_config()
    except Exception:
        return 1

    token_a = os.environ.get(USER_A_TOKEN_ENV, "").strip()
    token_b = os.environ.get(USER_B_TOKEN_ENV, "").strip()
    if (
        not token_a
        or not token_b
        or hmac.compare_digest(token_a, token_b)
    ):
        del token_a, token_b
        print("Distinct process tokens: FAIL")
        print("Audit result: UNVERIFIED")
        return 1

    user_a_id = _resolve_user_id(
        config["SUPABASE_URL"],
        config["SUPABASE_ANON_KEY"],
        token_a,
    )
    user_b_id = _resolve_user_id(
        config["SUPABASE_URL"],
        config["SUPABASE_ANON_KEY"],
        token_b,
    )
    del token_a, token_b

    if (
        user_a_id is None
        or user_b_id is None
        or user_a_id == user_b_id
    ):
        print("Token validation: FAIL")
        print("Audit result: UNVERIFIED")
        return 1

    print("Distinct staging token identities: PASS")

    try:
        results = _read_only_audit(database_url, (user_a_id, user_b_id))
    except Exception:
        print("Read-only database audit: FAIL")
        print("Audit result: UNVERIFIED")
        return 1
    finally:
        del user_a_id, user_b_id

    print("Read-only database transaction: PASS")
    conference_count = int(results["conference_count"])
    saved_count = int(results["saved_association_count"])
    token_count = int(results["token_count_today"])
    token_count_for_users = int(results["token_count_today_for_test_users"])
    user_count_today = int(results["user_count_today"])
    preference_updates_today = int(
        results["preference_updates_today_for_test_users"]
    )
    user_results = results["test_users"]
    users_found = sum(row is not None for row in user_results)
    test_users_created_today = sum(
        row is not None and row["created_today"] is True
        for row in user_results
    )
    preference_rows_found = sum(
        row is not None
        and row["daily_deadline_digest_enabled"] is not None
        and row["weekly_new_conference_digest_enabled"] is not None
        for row in user_results
    )

    print(
        "Disposable conference fixtures:",
        conference_count,
        "PASS" if conference_count == 0 else "FAIL",
    )
    print(
        "Saved associations linked to disposable fixtures:",
        saved_count,
        "PASS" if saved_count == 0 else "FAIL",
    )
    print("Unsubscribe-token rows created today:", token_count)
    print(
        "Test-user token rows created today:",
        token_count_for_users,
        "PASS" if token_count_for_users == 0 else "UNVERIFIED",
    )
    print("Public user rows found for token identities:", f"{users_found}/2")
    print(
        "Preference rows found for token identities:",
        f"{preference_rows_found}/2",
        "PASS" if preference_rows_found == 2 else "UNVERIFIED",
    )
    print(
        "Public user rows created today:",
        user_count_today,
        "(all staging users)",
    )
    print(
        "Token identities created today:",
        f"{test_users_created_today}/2",
    )
    print(
        "Test-user preference rows updated today:",
        preference_updates_today,
    )

    for label, row in zip(("A", "B"), user_results):
        if row is None:
            print(f"User {label} preferences: UNVERIFIED")
            continue
        print(
            f"User {label} preferences: "
            f"daily={_display_boolean(row['daily_deadline_digest_enabled'])}, "
            f"weekly={_display_boolean(row['weekly_new_conference_digest_enabled'])}"
        )

    print("Original preference baseline comparison: UNVERIFIED")
    print("User create/delete comparison: UNVERIFIED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
