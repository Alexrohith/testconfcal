from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.email_service import (
    EmailConfigurationError,
    EmailDeliveryService,
    EmailDeliveryOutcomeUnknown,
    EmailDeliveryResult,
    create_email_delivery_service,
)
from app.models.conference import EmailDigestDelivery
from app.staging_worker_safety import (
    is_staging_environment,
    require_staging_worker_scope,
)


DEFAULT_BATCH_SIZE = 100
MAX_BATCH_SIZE = 1000


@dataclass
class EmailRetrySummary:
    eligible_deliveries: int = 0
    processed_deliveries: int = 0
    sent: int = 0
    already_sent: int = 0
    retry_scheduled: int = 0
    retry_deferred: int = 0
    in_progress: int = 0
    failed: int = 0
    outcome_unknown: int = 0


def process_email_delivery_retries(
    db: Session,
    email_service: EmailDeliveryService | None = None,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    delivery_ids: Collection[int] | None = None,
    recipient_user_ids: Collection[UUID] | None = None,
) -> EmailRetrySummary:
    require_staging_worker_scope(
        worker="retry",
        recipient_user_ids=recipient_user_ids,
        delivery_ids=delivery_ids,
        email_service=email_service,
    )
    if (
        isinstance(batch_size, bool)
        or not isinstance(batch_size, int)
        or not 1 <= batch_size <= MAX_BATCH_SIZE
    ):
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}.")
    current_time = _utc_datetime(now)
    delivery = EmailDigestDelivery
    eligible = or_(
        and_(
            delivery.status == "failed",
            delivery.next_attempt_at.is_not(None),
            delivery.next_attempt_at <= current_time,
        ),
        and_(
            delivery.status == "processing",
            delivery.claim_expires_at.is_not(None),
            delivery.claim_expires_at <= current_time,
        ),
    )
    eligible_query = select(delivery.id).where(eligible)
    if delivery_ids is not None:
        eligible_query = eligible_query.where(delivery.id.in_(delivery_ids))
    if recipient_user_ids is not None:
        eligible_query = eligible_query.where(
            delivery.user_id.in_(recipient_user_ids)
        )
    selected_delivery_ids = db.execute(
        eligible_query
        .order_by(
            func.coalesce(
                delivery.next_attempt_at,
                delivery.claim_expires_at,
            ),
            delivery.id,
        )
        .limit(batch_size)
    ).scalars().all()
    db.commit()

    summary = EmailRetrySummary(eligible_deliveries=len(selected_delivery_ids))
    if not selected_delivery_ids:
        return summary

    service = (
        email_service
        if email_service is not None
        else create_email_delivery_service(db)
    )
    for delivery_id in selected_delivery_ids:
        result = service.retry_delivery(delivery_id, now=current_time)
        summary.processed_deliveries += 1
        _count_result(summary, result)
    return summary


def _count_result(summary: EmailRetrySummary, result: EmailDeliveryResult) -> None:
    status_field = {
        "sent": "sent",
        "already_sent": "already_sent",
        "retry_scheduled": "retry_scheduled",
        "retry_deferred": "retry_deferred",
        "in_progress": "in_progress",
        "failed": "failed",
        "outcome_unknown": "outcome_unknown",
    }.get(result.status)
    if status_field is None:
        raise RuntimeError(f"Unsupported email delivery result: {result.status}")
    setattr(summary, status_field, getattr(summary, status_field) + 1)


def _utc_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("The email retry clock must include a timezone.")
    return value.astimezone(timezone.utc)


def _print_summary(
    summary: EmailRetrySummary,
    execution_id: str = "unknown",
    duration_seconds: float = 0.0,
) -> None:
    print(
        "Email delivery retry processing: "
        f"execution_id={execution_id} stream=email_retry "
        f"duration_seconds={duration_seconds:.3f} outcome=completed "
        f"eligible={summary.eligible_deliveries} "
        f"processed={summary.processed_deliveries} "
        f"sent={summary.sent} "
        f"already_sent={summary.already_sent} "
        f"retry_scheduled={summary.retry_scheduled} "
        f"retry_deferred={summary.retry_deferred} "
        f"in_progress={summary.in_progress} "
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
    try:
        with SessionLocal() as db:
            summary = process_email_delivery_retries(db, now=now)
    except (
        EmailConfigurationError,
        EmailDeliveryOutcomeUnknown,
        SQLAlchemyError,
    ) as exc:
        print(
            "Email delivery retry worker failed: "
            f"execution_id={execution_id} stream=email_retry "
            f"duration_seconds={time.monotonic() - started_at:.3f} "
            f"outcome=failed error_category={type(exc).__name__}"
        )
        return 1

    _print_summary(summary, execution_id, time.monotonic() - started_at)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
