import os
import time
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    DateTime,
    Integer,
    String,
    Text,
    Uuid,
    column,
    select,
    table,
    text,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import get_setting
from app.database import SessionLocal
from app.email_service import (
    EmailConfigurationError,
    EmailDeliveryOutcomeUnknown,
    EmailDeliveryResult,
    create_email_delivery_service,
)
from app.email_templates import EmailConference, EmailTemplateContext
from app.models.conference import Conference, UserEmailPreference
from app.staging_worker_safety import (
    is_staging_environment,
    require_staging_worker_scope,
)


DEFAULT_FRONTEND_URL = "https://confcal-five.vercel.app"
UTC_POSTGRES_TIME_ZONES = {
    "utc",
    "etc/utc",
    "gmt",
    "etc/gmt",
    "uct",
    "universal",
    "zulu",
    "+00",
    "+00:00",
}

_users = table(
    "users",
    column("id", Uuid(as_uuid=True)),
    column("email", Text),
    column("name", Text),
)
_conference_category_links = table(
    "conference_categories",
    column("conference_id", Integer),
    column("category_id", Integer),
)
_categories = table(
    "categories",
    column("id", Integer),
    column("name", String),
    column("display_name", String),
)
_sync_runs = table(
    "sync_runs",
    column("id", BigInteger),
    column("source", String),
    column("status", String),
    column("started_at", DateTime(timezone=True)),
    column("finished_at", DateTime(timezone=True)),
    column("github_run_id", BigInteger),
    column("github_run_attempt", Integer),
)


class WeeklyDigestEmailService(Protocol):
    def send_weekly_new_conference_digest(
        self,
        user_id: UUID,
        recipient_email: str,
        logical_key: str,
        context: EmailTemplateContext,
        conferences: list[EmailConference],
        now: datetime | None = None,
    ) -> EmailDeliveryResult: ...


class ConferenceCreatedAtTimezoneError(RuntimeError):
    pass


class SuccessfulSyncRequiredError(RuntimeError):
    pass


@dataclass(frozen=True)
class WeeklyReportingPeriod:
    sync_run_id: int
    start_utc: datetime
    end_utc: datetime
    logical_key: str


@dataclass
class WeeklyNewConferenceDigestSummary:
    period_start: datetime
    period_end_exclusive: datetime
    opted_in_users: int = 0
    new_conferences: int = 0
    users_without_new_conferences: int = 0
    users_disabled_before_send: int = 0
    users_without_email: int = 0
    digests_attempted: int = 0
    digests_sent: int = 0
    already_sent: int = 0
    in_progress: int = 0
    retry_deferred: int = 0
    retry_scheduled: int = 0
    failed: int = 0
    outcome_unknown: int = 0


def weekly_reporting_period(
    sync_run_id: int,
    finished_at: datetime,
) -> WeeklyReportingPeriod:
    if (
        isinstance(sync_run_id, bool)
        or not isinstance(sync_run_id, int)
        or sync_run_id < 1
    ):
        raise ValueError("A successful IEEE sync run ID is required.")
    end_utc = _utc_datetime(finished_at)
    start_utc = end_utc - timedelta(days=7)
    return WeeklyReportingPeriod(
        sync_run_id=sync_run_id,
        start_utc=start_utc,
        end_utc=end_utc,
        logical_key=f"weekly:sync:{sync_run_id}",
    )


def process_weekly_new_conference_digests(
    db: Session,
    email_service: WeeklyDigestEmailService | None = None,
    app_url: str | None = None,
    expected_sync_workflow_run_id: int | None = None,
    expected_sync_workflow_run_attempt: int | None = None,
    now: datetime | None = None,
    recipient_user_ids: Collection[UUID] | None = None,
) -> WeeklyNewConferenceDigestSummary:
    require_staging_worker_scope(
        worker="weekly",
        recipient_user_ids=recipient_user_ids,
        email_service=email_service,
    )
    _verify_created_at_timezone(db)
    sync_run = _latest_successful_sync_run(
        db,
        expected_sync_workflow_run_id,
        expected_sync_workflow_run_attempt,
        now,
    )
    period = weekly_reporting_period(
        sync_run.id,
        _sync_finished_at_utc(
            sync_run.finished_at,
            db.get_bind().dialect.name,
        ),
    )
    summary = WeeklyNewConferenceDigestSummary(
        period_start=period.start_utc,
        period_end_exclusive=period.end_utc,
    )
    service = (
        email_service
        if email_service is not None
        else create_email_delivery_service(db)
    )
    frontend_origin = (
        app_url
        if app_url is not None
        else get_setting("FRONTEND_URL", DEFAULT_FRONTEND_URL)
    ).strip().rstrip("/")

    users_query = (
        select(
            UserEmailPreference.user_id.label("user_id"),
            _users.c.email.label("email"),
            _users.c.name.label("name"),
        )
        .select_from(
            UserEmailPreference.__table__.join(
                _users,
                _users.c.id == UserEmailPreference.user_id,
            )
        )
        .where(UserEmailPreference.weekly_new_conference_digest_enabled.is_(True))
        .order_by(UserEmailPreference.user_id)
    )
    if recipient_user_ids is not None:
        users_query = users_query.where(
            UserEmailPreference.user_id.in_(recipient_user_ids)
        )
    users = db.execute(users_query).all()
    summary.opted_in_users = len(users)

    created_at_start = period.start_utc.replace(tzinfo=None)
    created_at_end = period.end_utc.replace(tzinfo=None)
    conference_rows = db.execute(
        select(
            Conference.id.label("conference_id"),
            Conference.title.label("title"),
            Conference.start_date.label("start_date"),
            Conference.end_date.label("end_date"),
            Conference.paper_deadline.label("paper_deadline"),
            Conference.website.label("website"),
        )
        .where(
            Conference.created_at >= created_at_start,
            Conference.created_at < created_at_end,
        )
        .order_by(Conference.created_at, Conference.id)
    ).all()
    conference_ids = [row.conference_id for row in conference_rows]
    categories_by_conference = _conference_categories(db, conference_ids)
    db.commit()

    summary.new_conferences = len(conference_rows)
    if not conference_rows:
        summary.users_without_new_conferences = len(users)
        return summary

    conferences = [
        EmailConference(
            conference_id=row.conference_id,
            title=row.title,
            start_date=row.start_date,
            end_date=row.end_date,
            paper_deadline=row.paper_deadline,
            categories=categories_by_conference[row.conference_id],
            website_url=row.website,
        )
        for row in conference_rows
    ]

    for user in users:
        preference_enabled = (
            db.query(UserEmailPreference.weekly_new_conference_digest_enabled)
            .filter(UserEmailPreference.user_id == user.user_id)
            .scalar()
        )
        if preference_enabled is not True:
            summary.users_disabled_before_send += 1
            continue
        if not user.email or not user.email.strip():
            summary.users_without_email += 1
            continue

        context = _template_context(frontend_origin, user.name)
        summary.digests_attempted += 1
        result = service.send_weekly_new_conference_digest(
            user.user_id,
            user.email,
            period.logical_key,
            context,
            conferences,
        )
        _count_delivery_result(summary, result)

    return summary


def _conference_categories(
    db: Session,
    conference_ids: list[int],
) -> dict[int, list[str]]:
    categories_by_conference = {conference_id: [] for conference_id in conference_ids}
    if not conference_ids:
        return categories_by_conference

    rows = db.execute(
        select(
            _conference_category_links.c.conference_id,
            _categories.c.name,
            _categories.c.display_name,
        )
        .select_from(
            _conference_category_links.join(
                _categories,
                _categories.c.id == _conference_category_links.c.category_id,
            )
        )
        .where(_conference_category_links.c.conference_id.in_(conference_ids))
        .order_by(
            _conference_category_links.c.conference_id,
            _categories.c.display_name,
        )
    ).all()
    for row in rows:
        display_name = (
            row.display_name.strip()
            if isinstance(row.display_name, str)
            else ""
        )
        category_name = display_name or (
            row.name.strip() if isinstance(row.name, str) else ""
        )
        if category_name:
            categories_by_conference[row.conference_id].append(category_name)
    return categories_by_conference


def _template_context(app_url: str, recipient_name: str | None) -> EmailTemplateContext:
    return EmailTemplateContext(
        app_url=app_url,
        preferences_url=f"{app_url}/settings/email",
        unsubscribe_url=f"{app_url}/email/unsubscribe",
        recipient_name=recipient_name,
    )


def _verify_created_at_timezone(db: Session) -> None:
    if Conference.__table__.c.created_at.type.timezone:
        raise ConferenceCreatedAtTimezoneError(
            "The weekly digest expects the legacy timezone-naive "
            "conferences.created_at column.",
        )

    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        return
    if dialect != "postgresql":
        raise ConferenceCreatedAtTimezoneError(
            "Unsupported database dialect for conference creation timestamps: "
            f"{dialect}",
        )

    timezone_name = db.execute(text("SHOW TIME ZONE")).scalar_one()
    if not _is_utc_timezone(timezone_name):
        raise ConferenceCreatedAtTimezoneError(
            "The weekly digest requires a UTC PostgreSQL session timezone because "
            "conferences.created_at is stored without timezone information.",
        )


def _latest_successful_sync_run(
    db: Session,
    expected_workflow_run_id: int | None,
    expected_workflow_run_attempt: int | None,
    now: datetime | None,
):
    if (
        isinstance(expected_workflow_run_id, bool)
        or not isinstance(expected_workflow_run_id, int)
        or expected_workflow_run_id < 1
        or isinstance(expected_workflow_run_attempt, bool)
        or not isinstance(expected_workflow_run_attempt, int)
        or expected_workflow_run_attempt < 1
    ):
        raise SuccessfulSyncRequiredError(
            "The weekly digest requires a correlated GitHub sync run.",
        )

    latest_run = db.execute(
        select(
            _sync_runs.c.id,
            _sync_runs.c.status,
            _sync_runs.c.started_at,
            _sync_runs.c.finished_at,
            _sync_runs.c.github_run_id,
            _sync_runs.c.github_run_attempt,
        )
        .where(_sync_runs.c.source == "IEEE")
        .order_by(_sync_runs.c.started_at.desc(), _sync_runs.c.id.desc())
        .limit(1)
    ).first()
    if (
        latest_run is None
        or latest_run.status != "success"
        or latest_run.finished_at is None
        or latest_run.github_run_id != expected_workflow_run_id
        or latest_run.github_run_attempt != expected_workflow_run_attempt
    ):
        raise SuccessfulSyncRequiredError(
            "The latest IEEE database sync is not the correlated successful run.",
        )

    dialect = db.get_bind().dialect.name
    finished_at = _sync_finished_at_utc(latest_run.finished_at, dialect)
    started_at = _sync_finished_at_utc(latest_run.started_at, dialect)
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    if (
        finished_at < started_at
        or finished_at > current_time
        or started_at > current_time
        or current_time - started_at > timedelta(hours=72)
        or current_time - finished_at > timedelta(hours=72)
    ):
        raise SuccessfulSyncRequiredError(
            "The correlated IEEE database sync is incomplete or stale.",
        )
    return latest_run


def _sync_finished_at_utc(value: datetime, dialect: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        if dialect != "sqlite":
            raise SuccessfulSyncRequiredError(
                "The successful IEEE sync completion timestamp must include "
                "a timezone.",
            )
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_utc_timezone(timezone_name: str) -> bool:
    return (
        isinstance(timezone_name, str)
        and timezone_name.strip().casefold() in UTC_POSTGRES_TIME_ZONES
    )


def _utc_datetime(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("The weekly digest clock must include a timezone.")
    return value.astimezone(timezone.utc)


def _count_delivery_result(
    summary: WeeklyNewConferenceDigestSummary,
    result: EmailDeliveryResult,
) -> None:
    status_field = {
        "sent": "digests_sent",
        "already_sent": "already_sent",
        "in_progress": "in_progress",
        "retry_deferred": "retry_deferred",
        "retry_scheduled": "retry_scheduled",
        "failed": "failed",
        "outcome_unknown": "outcome_unknown",
    }.get(result.status)
    if status_field is None:
        raise RuntimeError(f"Unsupported email delivery result: {result.status}")
    setattr(summary, status_field, getattr(summary, status_field) + 1)


def _print_summary(
    summary: WeeklyNewConferenceDigestSummary,
    execution_id: str = "unknown",
    duration_seconds: float = 0.0,
) -> None:
    outcome = (
        "completed_with_delivery_errors"
        if summary.retry_scheduled or summary.failed or summary.outcome_unknown
        else "completed"
    )
    print(
        "Weekly new-conference digest processing: "
        f"execution_id={execution_id} stream=weekly_new_conference "
        f"duration_seconds={duration_seconds:.3f} outcome={outcome} "
        f"period_start={summary.period_start.isoformat()} "
        f"period_end_exclusive={summary.period_end_exclusive.isoformat()} "
        f"opted_in_users={summary.opted_in_users} "
        f"new_conferences={summary.new_conferences} "
        f"no_new_conference_users={summary.users_without_new_conferences} "
        f"disabled_before_send={summary.users_disabled_before_send} "
        f"users_without_email={summary.users_without_email} "
        f"digests_attempted={summary.digests_attempted} "
        f"digests_sent={summary.digests_sent} "
        f"already_sent={summary.already_sent} "
        f"in_progress={summary.in_progress} "
        f"retry_deferred={summary.retry_deferred} "
        f"retry_scheduled={summary.retry_scheduled} "
        f"failed={summary.failed} "
        f"outcome_unknown={summary.outcome_unknown}"
    )


def _required_positive_integer_env(name: str) -> int:
    value = os.getenv(name)
    if not value or not value.isdecimal():
        raise SuccessfulSyncRequiredError(
            f"The required sync correlation value {name} is missing or invalid.",
        )
    parsed = int(value)
    if parsed < 1:
        raise SuccessfulSyncRequiredError(
            f"The required sync correlation value {name} is missing or invalid.",
        )
    return parsed


def main() -> int:
    if is_staging_environment():
        print(
            "Staging worker CLI refused; use the scoped staging integration test."
        )
        return 1
    execution_id = uuid4().hex
    started_at = time.monotonic()
    now = datetime.now(timezone.utc)
    try:
        expected_run_id = _required_positive_integer_env(
            "SYNC_WORKFLOW_RUN_ID"
        )
        expected_run_attempt = _required_positive_integer_env(
            "SYNC_WORKFLOW_RUN_ATTEMPT"
        )
        with SessionLocal() as db:
            summary = process_weekly_new_conference_digests(
                db,
                expected_sync_workflow_run_id=expected_run_id,
                expected_sync_workflow_run_attempt=expected_run_attempt,
                now=now,
            )
    except (
        ConferenceCreatedAtTimezoneError,
        EmailConfigurationError,
        EmailDeliveryOutcomeUnknown,
        SuccessfulSyncRequiredError,
        SQLAlchemyError,
    ) as exc:
        print(
            "Weekly new-conference digest worker failed: "
            f"execution_id={execution_id} stream=weekly_new_conference "
            f"duration_seconds={time.monotonic() - started_at:.3f} "
            f"outcome=failed error_category={type(exc).__name__}"
        )
        return 1

    _print_summary(summary, execution_id, time.monotonic() - started_at)
    if summary.retry_scheduled or summary.failed or summary.outcome_unknown:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
