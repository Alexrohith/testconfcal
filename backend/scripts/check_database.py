import os
import sys

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError


def sanitize_driver_error(error: BaseException) -> tuple[str, str]:
    message = str(error).lower()
    sqlstate = getattr(error, "sqlstate", None)

    if (isinstance(sqlstate, str) and sqlstate.startswith("28")) or any(
        phrase in message
        for phrase in (
            "password authentication failed",
            "authentication failed",
            "no password supplied",
        )
    ):
        cause = "Authentication failed for the configured database."
    elif any(
        phrase in message
        for phrase in (
            "could not translate host name",
            "name or service not known",
            "temporary failure in name resolution",
            "nodename nor servname provided",
            "no such host",
        )
    ):
        cause = "DNS resolution failed for the configured database host."
    elif any(
        phrase in message
        for phrase in (
            "certificate verify failed",
            "certificate validation failed",
            "ssl syscall",
            "ssl error",
            "ssl connection",
            "server does not support ssl",
        )
    ):
        cause = "SSL negotiation or certificate validation failed."
    elif any(
        phrase in message
        for phrase in ("timeout expired", "timed out", "connection timeout")
    ):
        cause = "The database connection timed out."
    elif "connection refused" in message:
        cause = "The database host refused the connection."
    else:
        cause = "The database driver reported an unclassified connection failure."

    return type(error).__name__, cause


def inspect_connection(engine: Engine) -> tuple[str, str]:
    with engine.connect() as connection:
        result = connection.execute(
            text("SELECT current_database(), current_setting('TimeZone')")
        )
        database_name, timezone = result.one()
    return str(database_name), str(timezone)


def main() -> int:
    if os.getenv("CONFCAL_ENV", "").strip().lower() != "staging":
        print("Refusing to connect: set CONFCAL_ENV=staging first.")
        return 2

    from app.database import engine

    try:
        database_name, timezone = inspect_connection(engine)
    except SQLAlchemyError as exc:
        driver_error = getattr(exc, "orig", None) or exc
        error_type, message = sanitize_driver_error(driver_error)
        print(f"Staging database connection failed ({error_type}): {message}")
        return 1

    if timezone.upper() != "UTC":
        print(
            f"Connected to staging database '{database_name}', "
            f"but session timezone is {timezone!r}, not UTC."
        )
        return 1

    print(
        f"Connected to staging database '{database_name}' "
        f"(session timezone: {timezone})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
