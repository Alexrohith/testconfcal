import hmac
import os
import re
import unittest
from collections.abc import Mapping
from contextlib import contextmanager


USER_A_TOKEN_ENV = "CONFCAL_STAGING_TEST_USER_A_ACCESS_TOKEN"
USER_B_TOKEN_ENV = "CONFCAL_STAGING_TEST_USER_B_ACCESS_TOKEN"
SAFE_PATCH_ERROR_DETAILS = {
    "Supabase authentication is temporarily unavailable.",
    "Supabase returned an invalid authenticated user.",
    "Email preferences could not be saved right now.",
}


def _safe_patch_error_body(response) -> str:
    try:
        body = response.json()
    except ValueError:
        return "<non-JSON response body>"

    if (
        isinstance(body, dict)
        and set(body) == {"detail"}
        and isinstance(body["detail"], str)
        and body["detail"] in SAFE_PATCH_ERROR_DETAILS
    ):
        return repr(body)
    return "<unexpected JSON body redacted>"


def _require_staging_mode(environ: Mapping[str, str] | None = None) -> None:
    source = os.environ if environ is None else environ
    if source.get("CONFCAL_ENV", "").strip().lower() != "staging":
        raise RuntimeError("Staging API tests require CONFCAL_ENV=staging.")


def _validate_staging_project():
    _require_staging_mode()
    from app.config import (
        APPROVED_STAGING_PROJECT_REF,
        _validate_staging_database_url,
        _validate_staging_supabase_url,
        load_runtime_config,
    )
    from urllib.parse import urlsplit

    config = load_runtime_config()
    project_ref = config.get("CONFCAL_STAGING_PROJECT_REF", "").strip().lower()
    if project_ref != APPROVED_STAGING_PROJECT_REF:
        raise RuntimeError(
            "Staging project reference does not match the approved project."
        )
    _validate_staging_database_url(
        config.get("DATABASE_URL", ""),
        APPROVED_STAGING_PROJECT_REF,
    )
    _validate_staging_supabase_url(
        config.get("SUPABASE_URL", ""),
        APPROVED_STAGING_PROJECT_REF,
    )
    supabase_url = urlsplit(config["SUPABASE_URL"])
    if supabase_url.path not in ("", "/") or supabase_url.query or supabase_url.fragment:
        raise RuntimeError(
            "Staging SUPABASE_URL must be the project API root without a path."
        )
    return config


def _read_access_tokens(
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    source = os.environ if environ is None else environ
    user_a_token = source.get(USER_A_TOKEN_ENV, "").strip()
    user_b_token = source.get(USER_B_TOKEN_ENV, "").strip()
    if not user_a_token or not user_b_token:
        raise unittest.SkipTest(
            "Authenticated staging API tests require both disposable user tokens."
        )
    if hmac.compare_digest(user_a_token, user_b_token):
        raise unittest.SkipTest(
            "Authenticated staging API tests require two distinct user tokens."
        )
    return user_a_token, user_b_token


class StagingTokenGateTests(unittest.TestCase):
    def test_missing_process_tokens_refuse_authenticated_test_setup(self):
        with self.assertRaises(unittest.SkipTest):
            _read_access_tokens({})

    def test_one_missing_process_token_refuses_authenticated_test_setup(self):
        with self.assertRaises(unittest.SkipTest):
            _read_access_tokens({USER_A_TOKEN_ENV: "placeholder-only"})

    def test_identical_tokens_refuse_authenticated_test_setup(self):
        placeholders = {
            USER_A_TOKEN_ENV: "not-a-real-token",
            USER_B_TOKEN_ENV: "not-a-real-token",
        }
        with self.assertRaises(unittest.SkipTest):
            _read_access_tokens(placeholders)

    def test_production_mode_is_rejected_before_staging_configuration_load(self):
        with self.assertRaisesRegex(RuntimeError, "CONFCAL_ENV=staging"):
            _require_staging_mode({"CONFCAL_ENV": "production"})


@contextmanager
def _assert_no_database_statements(test_case):
    from sqlalchemy import event

    from app.database import engine

    statements = []

    def capture_statement(*args):
        statement = args[2]
        if isinstance(statement, str):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)
    test_case.assertFalse(statements, "A database statement unexpectedly ran.")


class StagingPublicApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _validate_staging_project()

        from fastapi.testclient import TestClient

        from app.main import app

        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()

    def test_missing_and_malformed_authentication_return_401(self):
        with _assert_no_database_statements(self):
            missing = self.client.get("/api/email-preferences")
            malformed = self.client.get(
                "/api/conferences/saved",
                headers={"Authorization": "Basic malformed"},
            )
            empty_bearer = self.client.get(
                "/api/email-preferences",
                headers={"Authorization": "Bearer"},
            )

        for response in (missing, malformed, empty_bearer):
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.headers.get("www-authenticate"), "Bearer")

    def test_unsubscribe_get_is_not_allowed_and_does_not_touch_database(self):
        with _assert_no_database_statements(self):
            response = self.client.get(
                "/api/email-unsubscribe",
                params={"token": "malformed"},
            )

        self.assertEqual(response.status_code, 405)

    def test_malformed_unsubscribe_posts_are_public_and_read_only(self):
        malformed_requests = (
            {"json": {}},
            {"json": {"token": "malformed"}},
            {
                "json": {"token": "malformed"},
                "params": {"token": "malformed"},
            },
        )
        with _assert_no_database_statements(self):
            responses = [
                self.client.post("/api/email-unsubscribe", **request)
                for request in malformed_requests
            ]

        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"status": "expired_or_invalid"})
            self.assertEqual(response.headers.get("cache-control"), "no-store")
            self.assertEqual(response.headers.get("referrer-policy"), "no-referrer")


class AuthenticatedStagingApiTestCase(unittest.TestCase):
    """Base for tests using two pre-provisioned disposable staging users."""

    @classmethod
    def setUpClass(cls):
        _validate_staging_project()
        token_a, token_b = _read_access_tokens()

        from fastapi.testclient import TestClient

        from app.auth import get_current_user_id
        from app.main import app

        cls.app = app
        cls.client = TestClient(app)
        try:
            user_a_id = get_current_user_id(f"Bearer {token_a}")
            user_b_id = get_current_user_id(f"Bearer {token_b}")
        except Exception:
            cls.client.close()
            raise RuntimeError(
                "Staging test tokens could not be validated by Supabase Auth."
            ) from None
        if user_a_id == user_b_id:
            cls.client.close()
            raise RuntimeError(
                "Staging test tokens must belong to two distinct disposable users."
            )

        cls.user_ids = (user_a_id, user_b_id)
        cls._access_tokens = {"user_a": token_a, "user_b": token_b}

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "client"):
            cls.client.close()
        if hasattr(cls, "_access_tokens"):
            cls._access_tokens.clear()

    def request_as_user(self, user: str, method: str, path: str, **kwargs):
        token = self._access_tokens[user]
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Authorization"] = f"Bearer {token}"
        return self.client.request(method, path, headers=headers, **kwargs)


class AuthenticatedStagingTokenReadinessTests(AuthenticatedStagingApiTestCase):
    def test_tokens_validate_as_two_distinct_staging_users(self):
        self.assertNotEqual(self.user_ids[0], self.user_ids[1])


class AuthenticatedStagingTransactionTestCase(AuthenticatedStagingApiTestCase):
    def setUp(self):
        from fastapi import HTTPException
        from sqlalchemy import event
        from sqlalchemy import select
        from sqlalchemy.exc import SQLAlchemyError
        from sqlalchemy.orm import Session
        from starlette.exceptions import HTTPException as StarletteHTTPException

        from app.database import engine, get_db
        from app.models.conference import UserEmailPreference

        self._engine = engine
        self._connection = None
        self._transaction = None
        self._conference_ids = set()
        self._unsubscribe_token_hashes = set()
        self._preference_snapshots = {}
        self._preference_model = UserEmailPreference
        self._test_session_type = Session
        self._sqlalchemy_error_diagnostics = []
        self._http_exception_diagnostics = []
        self._previous_get_db_override = self.app.dependency_overrides.get(
            get_db,
            None,
        )
        self._had_get_db_override = get_db in self.app.dependency_overrides
        self._get_db_dependency = get_db
        self.addCleanup(self._rollback_staging_transaction)

        def capture_sqlalchemy_error(exception_context):
            original = (
                exception_context.original_exception
                or exception_context.sqlalchemy_exception
            )
            sqlstate = getattr(original, "sqlstate", None) or getattr(
                original,
                "pgcode",
                None,
            )
            if (
                not isinstance(sqlstate, str)
                or not re.fullmatch(r"[0-9A-Z]{5}", sqlstate)
            ):
                sqlstate = None
            self._sqlalchemy_error_diagnostics.append(
                (type(original).__name__, sqlstate)
            )

        self._sqlalchemy_error_listener = capture_sqlalchemy_error
        event.listen(engine, "handle_error", self._sqlalchemy_error_listener)
        self.addCleanup(
            event.remove,
            engine,
            "handle_error",
            self._sqlalchemy_error_listener,
        )

        self._http_exception_handler_key = HTTPException
        self._had_http_exception_handler = (
            HTTPException in self.app.exception_handlers
        )
        self._previous_http_exception_handler = (
            self.app.exception_handlers.get(HTTPException)
        )
        if self._previous_http_exception_handler is None:
            self._previous_http_exception_handler = (
                self.app.exception_handlers.get(StarletteHTTPException)
            )
        if self._previous_http_exception_handler is None:
            raise RuntimeError("The original HTTPException handler is unavailable.")

        self._previous_middleware_stack = self.app.middleware_stack
        original_http_exception_handler = (
            self._previous_http_exception_handler
        )

        async def capture_preference_patch_exception(request, exception):
            if (
                request.method == "PATCH"
                and request.url.path == "/api/email-preferences"
                and exception.status_code == 503
                and exception.detail
                == "Email preferences could not be saved right now."
                and isinstance(exception.__cause__, SQLAlchemyError)
            ):
                sqlalchemy_exception = exception.__cause__
                driver_exception = getattr(
                    sqlalchemy_exception,
                    "orig",
                    None,
                )
                sqlstate = None
                if driver_exception is not None:
                    sqlstate = getattr(driver_exception, "sqlstate", None) or getattr(
                        driver_exception,
                        "pgcode",
                        None,
                    )
                if (
                    not isinstance(sqlstate, str)
                    or not re.fullmatch(r"[0-9A-Z]{5}", sqlstate)
                ):
                    sqlstate = None
                self._http_exception_diagnostics.append(
                    {
                        "exception_class": type(sqlalchemy_exception).__name__,
                        "sqlstate": sqlstate,
                        "stage": "email_preferences.patch",
                    }
                )

            return await original_http_exception_handler(request, exception)

        self.app.exception_handlers[HTTPException] = (
            capture_preference_patch_exception
        )
        self.app.middleware_stack = None
        self.addCleanup(self._restore_http_exception_handler)

        self._connection = engine.connect()
        self._transaction = self._connection.begin()

        for user_id in self.user_ids:
            row = self._connection.execute(
                select(UserEmailPreference.__table__).where(
                    UserEmailPreference.user_id == user_id
                )
            ).mappings().first()
            self._preference_snapshots[user_id] = (
                None if row is None else dict(row)
            )

        connection = self._connection

        def transactional_database_session():
            db = Session(bind=connection, join_transaction_mode="create_savepoint")
            try:
                yield db
            finally:
                db.close()

        self.app.dependency_overrides[get_db] = transactional_database_session

    def _restore_http_exception_handler(self):
        handler_key = self._http_exception_handler_key
        if self._had_http_exception_handler:
            self.app.exception_handlers[handler_key] = (
                self._previous_http_exception_handler
            )
        else:
            self.app.exception_handlers.pop(handler_key, None)
        self.app.middleware_stack = self._previous_middleware_stack

    def assert_email_preference_patch_succeeded(self, response):
        if response.status_code == 200:
            return

        database_errors = [
            f"{exception_type} (SQLSTATE {sqlstate or 'unavailable'})"
            for exception_type, sqlstate in self._sqlalchemy_error_diagnostics
        ]
        chained_errors = [
            f"{diagnostic['exception_class']} "
            f"(SQLSTATE {diagnostic['sqlstate'] or 'unavailable'}; "
            f"stage {diagnostic['stage']})"
            for diagnostic in self._http_exception_diagnostics
        ]
        self.fail(
            "Email-preference PATCH expected HTTP 200, got "
            f"{response.status_code}; response JSON: "
            f"{_safe_patch_error_body(response)}; "
            f"database errors: {database_errors!r}; "
            f"chained errors: {chained_errors!r}"
        )

    def _rollback_staging_transaction(self):
        if self._had_get_db_override:
            self.app.dependency_overrides[self._get_db_dependency] = (
                self._previous_get_db_override
            )
        else:
            self.app.dependency_overrides.pop(self._get_db_dependency, None)

        if self._connection is None:
            return
        if self._transaction is None:
            self._connection.close()
            return

        transaction_active = self._transaction.is_active
        try:
            if transaction_active:
                self._transaction.rollback()
        finally:
            self._connection.close()

        if not transaction_active:
            raise RuntimeError(
                "A staging API request ended the fixture transaction; "
                "cleanup could not be verified."
            )

        from sqlalchemy import select

        from app.models.conference import Conference, EmailUnsubscribeToken

        with self._engine.connect() as verification_connection:
            for conference_id in self._conference_ids:
                remaining = verification_connection.execute(
                    select(Conference.id).where(Conference.id == conference_id)
                ).first()
                if remaining is not None:
                    raise RuntimeError(
                        "A staging conference fixture remained after rollback."
                    )

            for token_hash in self._unsubscribe_token_hashes:
                remaining = verification_connection.execute(
                    select(EmailUnsubscribeToken.id).where(
                        EmailUnsubscribeToken.token_hash == token_hash
                    )
                ).first()
                if remaining is not None:
                    raise RuntimeError(
                        "A staging unsubscribe-token fixture remained after rollback."
                    )

            for user_id, snapshot in self._preference_snapshots.items():
                remaining = verification_connection.execute(
                    select(self._preference_model.__table__).where(
                        self._preference_model.user_id == user_id
                    )
                ).mappings().first()
                if (None if remaining is None else dict(remaining)) != snapshot:
                    raise RuntimeError(
                        "A staging user preference differed after rollback."
                    )

    def _create_conference_fixture(self):
        from datetime import date
        from uuid import uuid4

        from app.models.conference import Conference

        conference = Conference(
            source="confcal_staging_api_test",
            event_id=(uuid4().int % 2_000_000_000) + 1,
            title=f"Disposable staging API fixture {uuid4().hex}",
            start_date=date(2099, 1, 1),
            end_date=date(2099, 1, 2),
        )
        db = self._test_session_type(
            bind=self._connection,
            join_transaction_mode="create_savepoint",
        )
        try:
            db.add(conference)
            db.commit()
            self._conference_ids.add(conference.id)
            return conference.id
        finally:
            db.close()

    def _create_unsubscribe_token(self, user_id, stream_type):
        from app.email_unsubscribe import issue_unsubscribe_token

        db = self._test_session_type(
            bind=self._connection,
            join_transaction_mode="create_savepoint",
        )
        try:
            issued = issue_unsubscribe_token(db, user_id, stream_type)
            self._unsubscribe_token_hashes.add(issued.token_hash)
            return issued
        finally:
            db.close()

    def _select_unused_unsubscribe_stream(self, user_id):
        from datetime import datetime, timezone

        from sqlalchemy import select

        from app.models.conference import EmailUnsubscribeToken

        now = datetime.now(timezone.utc)
        for stream_type in (
            "daily_deadline_digest",
            "weekly_new_conference_digest",
        ):
            active_token = self._connection.execute(
                select(EmailUnsubscribeToken.id)
                .where(
                    EmailUnsubscribeToken.user_id == user_id,
                    EmailUnsubscribeToken.stream_type == stream_type,
                    EmailUnsubscribeToken.revoked_at.is_(None),
                    EmailUnsubscribeToken.expires_at > now,
                )
                .limit(1)
            ).first()
            if active_token is None:
                return stream_type
        raise unittest.SkipTest(
            "No unsubscribe stream is free of pre-existing active tokens."
        )


class AuthenticatedStagingEmailPreferenceTests(
    AuthenticatedStagingTransactionTestCase
):
    def test_both_users_can_get_email_preferences(self):
        for user in ("user_a", "user_b"):
            response = self.request_as_user(
                user,
                "GET",
                "/api/email-preferences",
            )
            self.assertEqual(response.status_code, 200)
            preferences = response.json()
            self.assertEqual(
                set(preferences),
                {
                    "daily_deadline_digest_enabled",
                    "weekly_new_conference_digest_enabled",
                },
            )
            self.assertTrue(all(type(value) is bool for value in preferences.values()))

    def test_patch_preferences_are_isolated_between_users(self):
        changes = {
            "user_a": {
                "daily_deadline_digest_enabled": True,
                "weekly_new_conference_digest_enabled": False,
            },
            "user_b": {
                "daily_deadline_digest_enabled": False,
                "weekly_new_conference_digest_enabled": True,
            },
        }
        for user, preferences in changes.items():
            response = self.request_as_user(
                user,
                "PATCH",
                "/api/email-preferences",
                json=preferences,
            )
            self.assert_email_preference_patch_succeeded(response)
            self.assertEqual(response.json(), preferences)

        for user, expected in changes.items():
            response = self.request_as_user(
                user,
                "GET",
                "/api/email-preferences",
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), expected)

    def test_user_a_cannot_read_or_modify_user_b_preferences(self):
        user_a_preferences = {
            "daily_deadline_digest_enabled": True,
            "weekly_new_conference_digest_enabled": False,
        }
        user_b_preferences = {
            "daily_deadline_digest_enabled": False,
            "weekly_new_conference_digest_enabled": True,
        }
        for user, preferences in (
            ("user_a", user_a_preferences),
            ("user_b", user_b_preferences),
        ):
            response = self.request_as_user(
                user,
                "PATCH",
                "/api/email-preferences",
                json=preferences,
            )
            self.assert_email_preference_patch_succeeded(response)

        read_as_user_a = self.request_as_user(
            "user_a",
            "GET",
            "/api/email-preferences",
            params={"user_id": str(self.user_ids[1])},
        )
        self.assertEqual(read_as_user_a.status_code, 200)
        self.assertEqual(read_as_user_a.json(), user_a_preferences)
        self.assertNotEqual(read_as_user_a.json(), user_b_preferences)

        attempted_update = self.request_as_user(
            "user_a",
            "PATCH",
            "/api/email-preferences",
            json={
                "user_id": str(self.user_ids[1]),
                "daily_deadline_digest_enabled": True,
            },
        )
        self.assertEqual(attempted_update.status_code, 422)

        read_as_user_b = self.request_as_user(
            "user_b",
            "GET",
            "/api/email-preferences",
        )
        self.assertEqual(read_as_user_b.status_code, 200)
        self.assertEqual(read_as_user_b.json(), user_b_preferences)


class AuthenticatedStagingSavedConferenceTests(
    AuthenticatedStagingTransactionTestCase
):
    def test_saved_list_save_and_unsave_are_user_scoped(self):
        conference_id = self._create_conference_fixture()

        initial_a = self.request_as_user(
            "user_a",
            "GET",
            "/api/conferences/saved",
        )
        initial_b = self.request_as_user(
            "user_b",
            "GET",
            "/api/conferences/saved",
        )
        self.assertEqual(initial_a.status_code, 200)
        self.assertEqual(initial_b.status_code, 200)
        self.assertNotIn(
            conference_id,
            [row["id"] for row in initial_a.json()["conferences"]],
        )
        self.assertNotIn(
            conference_id,
            [row["id"] for row in initial_b.json()["conferences"]],
        )

        saved_a = self.request_as_user(
            "user_a",
            "POST",
            f"/api/conferences/{conference_id}/save",
        )
        self.assertEqual(saved_a.status_code, 200)
        self.assertTrue(saved_a.json()["saved"])
        self.assertFalse(saved_a.json()["already_saved"])

        a_status = self.request_as_user(
            "user_a",
            "GET",
            f"/api/conferences/{conference_id}/saved",
        )
        b_status = self.request_as_user(
            "user_b",
            "GET",
            f"/api/conferences/{conference_id}/saved",
        )
        self.assertEqual(a_status.json()["saved"], True)
        self.assertEqual(b_status.json()["saved"], False)

        saved_b = self.request_as_user(
            "user_b",
            "POST",
            f"/api/conferences/{conference_id}/save",
        )
        self.assertEqual(saved_b.status_code, 200)
        self.assertTrue(saved_b.json()["saved"])

        unsaved_a = self.request_as_user(
            "user_a",
            "DELETE",
            f"/api/conferences/{conference_id}/save",
        )
        self.assertEqual(unsaved_a.status_code, 200)
        self.assertFalse(unsaved_a.json()["saved"])
        self.assertFalse(unsaved_a.json()["already_unsaved"])

        final_a = self.request_as_user(
            "user_a",
            "GET",
            "/api/conferences/saved",
        )
        final_b = self.request_as_user(
            "user_b",
            "GET",
            "/api/conferences/saved",
        )
        self.assertNotIn(
            conference_id,
            [row["id"] for row in final_a.json()["conferences"]],
        )
        self.assertIn(
            conference_id,
            [row["id"] for row in final_b.json()["conferences"]],
        )


class AuthenticatedStagingUnsubscribeTests(
    AuthenticatedStagingTransactionTestCase
):
    def test_token_creation_valid_post_and_repeated_post(self):
        user_id = self.user_ids[0]
        stream_type = self._select_unused_unsubscribe_stream(user_id)
        preference_field = (
            "daily_deadline_digest_enabled"
            if stream_type == "daily_deadline_digest"
            else "weekly_new_conference_digest_enabled"
        )
        enabled = self.request_as_user(
            "user_a",
            "PATCH",
            "/api/email-preferences",
            json={preference_field: True},
        )
        self.assert_email_preference_patch_succeeded(enabled)

        issued = self._create_unsubscribe_token(user_id, stream_type)
        from app.email_unsubscribe import hash_unsubscribe_token
        from app.models.conference import EmailUnsubscribeToken
        from sqlalchemy import select

        stored = self._connection.execute(
            select(EmailUnsubscribeToken.token_hash).where(
                EmailUnsubscribeToken.token_hash == issued.token_hash
            )
        ).scalar_one_or_none()
        self.assertTrue(
            isinstance(issued.token, str)
            and len(issued.token) == 43
            and hash_unsubscribe_token(issued.token) == stored,
            "The created unsubscribe token was not stored as its hash.",
        )

        first = self.client.post(
            "/api/email-unsubscribe",
            json={"token": issued.token},
        )
        repeated = self.client.post(
            "/api/email-unsubscribe",
            json={"token": issued.token},
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {"status": "unsubscribed"})
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json(), {"status": "already_unsubscribed"})

        preferences = self.request_as_user(
            "user_a",
            "GET",
            "/api/email-preferences",
        )
        self.assertFalse(preferences.json()[preference_field])

    def test_revoked_and_unknown_tokens_are_invalid(self):
        user_id = self.user_ids[1]
        stream_type = self._select_unused_unsubscribe_stream(user_id)
        preference_field = (
            "daily_deadline_digest_enabled"
            if stream_type == "daily_deadline_digest"
            else "weekly_new_conference_digest_enabled"
        )
        enabled = self.request_as_user(
            "user_b",
            "PATCH",
            "/api/email-preferences",
            json={preference_field: True},
        )
        self.assert_email_preference_patch_succeeded(enabled)

        issued = self._create_unsubscribe_token(user_id, stream_type)
        from app.email_unsubscribe import revoke_unsubscribe_token

        db = self._test_session_type(
            bind=self._connection,
            join_transaction_mode="create_savepoint",
        )
        try:
            self.assertTrue(revoke_unsubscribe_token(db, issued.token_hash))
        finally:
            db.close()

        revoked = self.client.post(
            "/api/email-unsubscribe",
            json={"token": issued.token},
        )
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(revoked.json(), {"status": "expired_or_invalid"})

        from secrets import token_urlsafe

        unknown_token = token_urlsafe(32)
        unknown = self.client.post(
            "/api/email-unsubscribe",
            json={"token": unknown_token},
        )
        self.assertEqual(unknown.status_code, 200)
        self.assertEqual(unknown.json(), {"status": "expired_or_invalid"})
