import os
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from dotenv import dotenv_values, load_dotenv
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


BACKEND_DIR = Path(__file__).resolve().parents[1]
PRODUCTION_FRONTEND_HOST = "confcal-five.vercel.app"
APPROVED_STAGING_PROJECT_REF = "cvzztniofwemqpoevbbt"


def runtime_environment(environ: Mapping[str, str] | None = None) -> str:
    source = os.environ if environ is None else environ
    environment = source.get("CONFCAL_ENV", "production").strip().lower()
    if environment not in {"production", "staging"}:
        raise RuntimeError("CONFCAL_ENV must be 'production' or 'staging'.")
    return environment


def load_runtime_config(
    backend_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Mapping[str, str]:
    if backend_dir is None:
        backend_dir = BACKEND_DIR
    environment = runtime_environment(environ)

    if environment == "production":
        if environ is None:
            load_dotenv(backend_dir / ".env")
            return os.environ
        return environ

    staging_file = backend_dir / ".env.staging"
    if not staging_file.is_file():
        raise RuntimeError(
            "Staging mode requires backend/.env.staging; copy "
            "backend/.env.staging.example and fill in its staging values."
        )

    values = {
        key: value
        for key, value in dotenv_values(staging_file, interpolate=False).items()
        if value is not None
    }
    required = (
        "DATABASE_URL",
        "CONFCAL_STAGING_PROJECT_REF",
        "SUPABASE_URL",
        "SUPABASE_ANON_KEY",
        "FRONTEND_URL",
    )
    missing = [
        key
        for key in required
        if not values.get(key, "").strip()
        or values[key].strip().lower().startswith("replace_with")
    ]
    if missing:
        raise RuntimeError(
            "Staging configuration is incomplete; set: " + ", ".join(missing)
        )

    project_ref = values["CONFCAL_STAGING_PROJECT_REF"].strip().lower()
    if project_ref != APPROVED_STAGING_PROJECT_REF:
        raise RuntimeError(
            "Staging project reference does not match the approved project."
        )

    _validate_staging_database_url(
        values["DATABASE_URL"],
        APPROVED_STAGING_PROJECT_REF,
    )
    _validate_staging_supabase_url(
        values["SUPABASE_URL"],
        APPROVED_STAGING_PROJECT_REF,
    )
    _validate_staging_frontend_url(values["FRONTEND_URL"])
    return values


def get_setting(name: str, default: str = "") -> str:
    config = load_runtime_config()
    value = config.get(name)
    if value is None or value == "":
        return default
    return value


def _validate_staging_database_url(database_url: str, project_ref: str) -> None:
    try:
        parsed_url = make_url(database_url)
    except ArgumentError:
        raise RuntimeError("Staging DATABASE_URL is not a valid database URL.") from None

    if project_ref.strip().lower() != APPROVED_STAGING_PROJECT_REF:
        raise RuntimeError(
            "Staging project reference does not match the approved project."
        )
    if parsed_url.get_backend_name() != "postgresql" or not parsed_url.host:
        raise RuntimeError("Staging DATABASE_URL must target PostgreSQL.")

    hostname = parsed_url.host.lower()
    direct_host = f"db.{APPROVED_STAGING_PROJECT_REF}.supabase.co"
    pooler_host = hostname.endswith(".pooler.supabase.com")
    pooler_username = (parsed_url.username or "").lower()
    if hostname != direct_host and not (
        pooler_host
        and pooler_username == f"postgres.{APPROVED_STAGING_PROJECT_REF}"
    ):
        raise RuntimeError(
            "Staging DATABASE_URL does not match the approved project."
        )


def _validate_staging_supabase_url(supabase_url: str, project_ref: str) -> None:
    if project_ref.strip().lower() != APPROVED_STAGING_PROJECT_REF:
        raise RuntimeError(
            "Staging project reference does not match the approved project."
        )
    try:
        parsed_url = urlsplit(supabase_url)
        port = parsed_url.port
    except ValueError:
        raise RuntimeError("Staging SUPABASE_URL is invalid.") from None
    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != f"{APPROVED_STAGING_PROJECT_REF}.supabase.co"
        or parsed_url.username is not None
        or parsed_url.password is not None
        or port not in (None, 443)
        or parsed_url.path not in ("", "/")
        or parsed_url.query
        or parsed_url.fragment
    ):
        raise RuntimeError(
            "Staging SUPABASE_URL must target the approved project API root."
        )


def _validate_staging_frontend_url(frontend_url: str) -> None:
    parsed_url = urlsplit(frontend_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
        raise RuntimeError("Staging FRONTEND_URL must be an HTTP(S) URL.")
    if parsed_url.hostname.lower() == PRODUCTION_FRONTEND_HOST:
        raise RuntimeError(
            "Staging FRONTEND_URL must not point to the production frontend."
        )
