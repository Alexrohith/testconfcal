import time
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import Integer, Text, Uuid, and_, column, select, table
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


DEADLINE_MILESTONES = (1, 3, 7)
DEFAULT_FRONTEND_URL = "https://confcal-five.vercel.app"

_users = table(
    "users",
    column("id", Uuid(as_uuid=True)),
    column("email", Text),
    column("name", Text),
)
_saved_conferences = table(
    "saved_conferences",
    column("user_id", Uuid(as_uuid=True)),
    column("conference_id", Integer),
)


class DailyDigestEmailService(Protocol):
    def send_daily_deadline_digest(
        self,
        user_id: UUID,
        recipient_email: str,
        logical_key: str,
        context: EmailTemplateContext,
        conferences: list[EmailConference],
        now: datetime | None = None,
    ) -> EmailDeliveryResult: ...


@dataclass
class DailyDeadlineDigestSummary:
    processing_date: date
    opted_in_users: int = 0
    users_with_qualifying_conferences: int = 0
    users_without_qualifying_conferences: int = 0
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


@dataclass
class _RecipientDigest:
    user_id: UUID
    email: str | None
    name: str | None
    conferences: list[EmailConference] = field(default_factory=list)


def utc_calendar_date(now: datetime | None = None) -> date:
    current_time = now if now is not None else datetime.now(timezone.utc)
    if current_time.tzinfo is None or current_time.utcoffset() is None:
        raise ValueError("The daily digest clock must include a timezone.")
    return current_time.astimezone(timezone.utc).date()


def process_daily_deadline_digests(
    db: Session,
    processing_date: date | None = None,
    email_service: DailyDigestEmailService | None = None,
    app_url: str | None = None,
    now: datetime | None = None,
    recipient_user_ids: Collection[UUID] | None = None,
) -> DailyDeadlineDigestSummary:
    require_staging_worker_scope(
        worker="daily",
        recipient_user_ids=recipient_user_ids,
        email_service=email_service,
    )
    if processing_date is not None and (
        not isinstance(processing_date, date)
        or isinstance(processing_date, datetime)
    ):
        raise ValueError("processing_date must be a calendar date, not a datetime.")
    run_date = (
        processing_date
        if processing_date is not None
        else utc_calendar_date(now)
    )
    delivery_time = _utc_datetime(now)
    summary = DailyDeadlineDigestSummary(processing_date=run_date)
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
    deadline_dates = tuple(
        run_date + timedelta(days=days_before)
        for days_before in DEADLINE_MILESTONES
    )

    statement = (
        select(
            UserEmailPreference.user_id.label("user_id"),
            _users.c.email.label("email"),
            _users.c.name.label("name"),
            Conference.id.label("conference_id"),
            Conference.title.label("title"),
            Conference.paper_deadline.label("paper_deadline"),
            Conference.website.label("website"),
        )
        .select_from(
            UserEmailPreference.__table__
            .join(_users, _users.c.id == UserEmailPreference.user_id)
            .outerjoin(
                _saved_conferences,
                _saved_conferences.c.user_id == UserEmailPreference.user_id,
            )
            .outerjoin(
                Conference.__table__,
                and_(
                    Conference.id == _saved_conferences.c.conference_id,
                    Conference.paper_deadline.in_(deadline_dates),
                ),
            )
        )
        .where(UserEmailPreference.daily_deadline_digest_enabled.is_(True))
        .order_by(
            UserEmailPreference.user_id,
            Conference.paper_deadline,
            Conference.id,
        )
    )
    if recipient_user_ids is not None:
        statement = statement.where(
            UserEmailPreference.user_id.in_(recipient_user_ids)
        )
    rows = db.execute(statement).all()
    db.commit()

    recipients: dict[UUID, _RecipientDigest] = {}
    deadline_days = {
        run_date + timedelta(days=days_before): days_before
        for days_before in DEADLINE_MILESTONES
    }
    for row in rows:
        recipient = recipients.get(row.user_id)
        if recipient is None:
            recipient = _RecipientDigest(row.user_id, row.email, row.name)
            recipients[row.user_id] = recipient
        if row.conference_id is None or row.paper_deadline is None:
            continue

        days_until_deadline = (row.paper_deadline - run_date).days
        if days_until_deadline not in DEADLINE_MILESTONES:
            continue
        recipient.conferences.append(
            EmailConference(
                conference_id=row.conference_id,
                title=row.title,
                paper_deadline=row.paper_deadline,
                days_until_deadline=deadline_days[row.paper_deadline],
                website_url=row.website,
            )
        )

    summary.opted_in_users = len(recipients)
    for recipient in recipients.values():
        if not recipient.conferences:
            summary.users_without_qualifying_conferences += 1
            continue
        summary.users_with_qualifying_conferences += 1
        preference_enabled = (
            db.query(UserEmailPreference.daily_deadline_digest_enabled)
            .filter(UserEmailPreference.user_id == recipient.user_id)
            .scalar()
        )
        if preference_enabled is not True:
            summary.users_disabled_before_send += 1
            continue
        if not recipient.email or not recipient.email.strip():
            summary.users_without_email += 1
            continue

        context = _template_context(frontend_origin, recipient.name)
        logical_key = f"daily:{run_date.isoformat()}"
        summary.digests_attempted += 1
        result = service.send_daily_deadline_digest(
            recipient.user_id,
            recipient.email,
            logical_key,
            context,
            recipient.conferences,
            now=delivery_time,
        )
        _count_delivery_result(summary, result)

    return summary


def _template_context(app_url: str, recipient_name: str | None) -> EmailTemplateContext:
    return EmailTemplateContext(
        app_url=app_url,
        preferences_url=f"{app_url}/settings/email",
        unsubscribe_url=f"{app_url}/email/unsubscribe",
        recipient_name=recipient_name,
    )


def _utc_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("The daily digest clock must include a timezone.")
    return value.astimezone(timezone.utc)


def _count_delivery_result(
    summary: DailyDeadlineDigestSummary,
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
    summary: DailyDeadlineDigestSummary,
    execution_id: str = "unknown",
    duration_seconds: float = 0.0,
) -> None:
    outcome = (
        "completed_with_delivery_errors"
        if summary.retry_scheduled or summary.failed or summary.outcome_unknown
        else "completed"
    )
    print(
        "Daily deadline digest processing: "
        f"execution_id={execution_id} stream=daily_deadline "
        f"duration_seconds={duration_seconds:.3f} outcome={outcome} "
        f"processing_date={summary.processing_date.isoformat()} "
        f"opted_in_users={summary.opted_in_users} "
        f"qualified_users={summary.users_with_qualifying_conferences} "
        f"no_qualifying_users={summary.users_without_qualifying_conferences} "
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


def main() -> int:
    if is_staging_environment():
        print(
            "Staging worker CLI refused; use the scoped staging integration test."
        )
        return 1
    execution_id = uuid4().hex
    started_at = time.monotonic()
    now = datetime.now(timezone.utc)
    processing_date = utc_calendar_date(now)
    try:
        with SessionLocal() as db:
            summary = process_daily_deadline_digests(
                db,
                processing_date=processing_date,
                now=now,
            )
    except (
        EmailConfigurationError,
        EmailDeliveryOutcomeUnknown,
        SQLAlchemyError,
    ) as exc:
        print(
            "Daily deadline digest worker failed: "
            f"execution_id={execution_id} stream=daily_deadline "
            f"duration_seconds={time.monotonic() - started_at:.3f} "
            "outcome=failed "
            f"processing_date={processing_date.isoformat()} "
            f"error_category={type(exc).__name__}"
        )
        return 1

    _print_summary(summary, execution_id, time.monotonic() - started_at)
    if summary.retry_scheduled or summary.failed or summary.outcome_unknown:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
