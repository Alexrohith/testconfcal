import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.conference import (
    EmailDigestDelivery,
    EmailGmailQuotaLock,
    EmailGmailQuotaReservation,
    EmailResendQuotaReservation,
    EmailResendQuotaUsage,
    UserEmailPreference,
)


EMAIL_STREAM_TYPES = (
    "daily_deadline",
    "weekly_new_conference",
    "transactional",
)
EMAIL_ERROR_CATEGORIES = ("transient", "rate_limited", "permanent", "unknown")
MAX_EMAIL_DELIVERY_ATTEMPTS = 6
RESEND_DAILY_EMAIL_LIMIT = 100
RESEND_MONTHLY_EMAIL_LIMIT = 3000
RESEND_DAILY_DIGEST_LIMIT = 85
GMAIL_SMTP_ROLLING_WINDOW = timedelta(hours=24)
GMAIL_SMTP_MESSAGE_LIMIT = 100
GMAIL_SMTP_DIGEST_LIMIT = 80
GMAIL_SMTP_ESSENTIAL_LIMIT = 20
EmailQuotaPriority = Literal["digest", "essential"]


@dataclass(frozen=True)
class EmailDeliveryClaim:
    delivery_id: int
    claim_token: UUID
    attempt_count: int


@dataclass(frozen=True)
class EmailQuotaReservationResult:
    allowed: bool
    retry_at: datetime | None = None
    error_code: str | None = None
    reservation_attempt_count: int | None = None
    reservation_status: Literal["reserved", "consumed"] | None = None
    reservation_is_new: bool = False


def _utc_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Email delivery timestamps must include a timezone.")
    return value.astimezone(timezone.utc)


def reserve_resend_email_quota(
    db: Session,
    delivery_id: int,
    attempt_count: int,
    priority: EmailQuotaPriority,
    now: datetime | None = None,
) -> EmailQuotaReservationResult:
    if isinstance(attempt_count, bool) or not isinstance(attempt_count, int) or attempt_count < 1:
        raise ValueError("attempt_count must be a positive integer.")
    if not isinstance(priority, str) or priority not in {"digest", "essential"}:
        raise ValueError("Unsupported email quota priority.")

    reserved_at = _utc_datetime(now)
    day_start = reserved_at.date()
    month_start = day_start.replace(day=1)
    usage = EmailResendQuotaUsage
    reservation = EmailResendQuotaReservation

    try:
        delivery_exists = (
            db.query(EmailDigestDelivery.id)
            .filter(EmailDigestDelivery.id == delivery_id)
            .with_for_update()
            .first()
        )
        if delivery_exists is None:
            raise ValueError("An existing email delivery is required for quota reservation.")

        existing = (
            db.query(reservation)
            .filter(
                reservation.delivery_id == delivery_id,
                reservation.status.in_(("reserved", "consumed")),
            )
            .order_by(
                case(
                    (reservation.attempt_count == attempt_count, 0),
                    else_=1,
                ),
                case(
                    (reservation.status == "consumed", 0),
                    else_=1,
                ),
                reservation.attempt_count,
            )
            .with_for_update()
            .first()
        )
        if existing is not None:
            db.commit()
            return EmailQuotaReservationResult(
                True,
                reservation_attempt_count=existing.attempt_count,
                reservation_status=existing.status,
            )

        db.execute(
            _insert_for_dialect(db, usage.__table__)
            .values(
                [
                    {"period_type": "day", "period_start": day_start},
                    {"period_type": "month", "period_start": month_start},
                ],
            )
            .on_conflict_do_nothing(
                index_elements=[usage.period_type, usage.period_start],
            )
        )
        reservation_id = db.execute(
            _insert_for_dialect(db, reservation.__table__)
            .values(
                delivery_id=delivery_id,
                attempt_count=attempt_count,
                period_day=day_start,
                period_month=month_start,
                priority=priority,
                status="reserved",
                created_at=reserved_at,
                updated_at=reserved_at,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    reservation.delivery_id,
                    reservation.attempt_count,
                ],
            )
            .returning(reservation.id)
        ).scalar_one_or_none()
        if reservation_id is None:
            existing = (
                db.query(reservation)
                .filter(
                    reservation.delivery_id == delivery_id,
                    reservation.attempt_count == attempt_count,
                )
                .one()
            )
            if existing.status in {"reserved", "consumed"}:
                db.commit()
                return EmailQuotaReservationResult(
                    True,
                    reservation_attempt_count=existing.attempt_count,
                    reservation_status=existing.status,
                )
            db.rollback()
            raise RuntimeError(
                "A released email quota reservation cannot be reused."
            )

        daily_conditions = [
            usage.period_type == "day",
            usage.period_start == day_start,
            usage.used_count < RESEND_DAILY_EMAIL_LIMIT,
        ]
        if priority == "digest":
            daily_conditions.append(
                usage.digest_count < RESEND_DAILY_DIGEST_LIMIT,
            )
        daily_reserved = db.execute(
            update(usage)
            .where(*daily_conditions)
            .values(
                used_count=usage.used_count + 1,
                digest_count=(
                    usage.digest_count + 1
                    if priority == "digest"
                    else usage.digest_count
                ),
                updated_at=reserved_at,
            )
            .returning(usage.used_count)
        ).scalar_one_or_none()
        if daily_reserved is None:
            daily_usage = db.execute(
                select(usage)
                .where(
                    usage.period_type == "day",
                    usage.period_start == day_start,
                )
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            monthly_usage = db.execute(
                select(usage)
                .where(
                    usage.period_type == "month",
                    usage.period_start == month_start,
                )
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if daily_usage is None:
                raise RuntimeError("The daily Resend quota bucket is missing.")
            if monthly_usage is None:
                raise RuntimeError("The monthly Resend quota bucket is missing.")
            if monthly_usage.used_count >= RESEND_MONTHLY_EMAIL_LIMIT:
                retry_at = max(
                    _next_day_start(reserved_at),
                    _next_month_start(reserved_at),
                )
                error_code = "resend_monthly_quota_exhausted"
                db.rollback()
                return EmailQuotaReservationResult(
                    False,
                    retry_at=retry_at,
                    error_code=error_code,
                )
            if daily_usage.used_count >= RESEND_DAILY_EMAIL_LIMIT:
                retry_at = _next_day_start(reserved_at)
                error_code = "resend_daily_quota_exhausted"
            else:
                retry_at = _next_day_start(reserved_at)
                error_code = "resend_daily_digest_target_reached"
            db.rollback()
            return EmailQuotaReservationResult(
                False,
                retry_at=retry_at,
                error_code=error_code,
            )

        monthly_reserved = db.execute(
            update(usage)
            .where(
                usage.period_type == "month",
                usage.period_start == month_start,
                usage.used_count < RESEND_MONTHLY_EMAIL_LIMIT,
            )
            .values(
                used_count=usage.used_count + 1,
                digest_count=(
                    usage.digest_count + 1
                    if priority == "digest"
                    else usage.digest_count
                ),
                updated_at=reserved_at,
            )
            .returning(usage.used_count)
        ).scalar_one_or_none()
        if monthly_reserved is None:
            if db.get(usage, ("month", month_start)) is None:
                raise RuntimeError("The monthly Resend quota bucket is missing.")
            retry_at = _next_month_start(reserved_at)
            db.rollback()
            return EmailQuotaReservationResult(
                False,
                retry_at=retry_at,
                error_code="resend_monthly_quota_exhausted",
            )

        db.commit()
        return EmailQuotaReservationResult(
            True,
            reservation_attempt_count=attempt_count,
            reservation_status="reserved",
        )
    except SQLAlchemyError:
        db.rollback()
        raise
    except (RuntimeError, ValueError):
        db.rollback()
        raise


def reserve_gmail_smtp_email_quota(
    db: Session,
    delivery_id: int,
    attempt_count: int,
    priority: EmailQuotaPriority,
    now: datetime | None = None,
) -> EmailQuotaReservationResult:
    if isinstance(attempt_count, bool) or not isinstance(attempt_count, int) or attempt_count < 1:
        raise ValueError("attempt_count must be a positive integer.")
    if not isinstance(priority, str) or priority not in {"digest", "essential"}:
        raise ValueError("Unsupported email quota priority.")

    reserved_at = _utc_datetime(now)
    cutoff = reserved_at - GMAIL_SMTP_ROLLING_WINDOW
    reservation = EmailGmailQuotaReservation
    lock = EmailGmailQuotaLock

    try:
        delivery_exists = (
            db.query(EmailDigestDelivery.id)
            .filter(EmailDigestDelivery.id == delivery_id)
            .with_for_update()
            .first()
        )
        if delivery_exists is None:
            raise ValueError("An existing email delivery is required for quota reservation.")

        lock_table = lock.__table__
        db.execute(
            _insert_for_dialect(db, lock_table)
            .values(id=1, updated_at=reserved_at)
            .on_conflict_do_update(
                index_elements=[lock_table.c.id],
                set_={"updated_at": reserved_at},
            )
        )
        db.execute(
            select(lock)
            .where(lock.id == 1)
            .with_for_update()
        ).scalar_one()

        existing = (
            db.query(reservation)
            .filter(
                reservation.delivery_id == delivery_id,
                reservation.status.in_(("reserved", "consumed")),
            )
            .order_by(reservation.created_at.desc(), reservation.id.desc())
            .with_for_update()
            .first()
        )
        if existing is not None:
            existing_created_at = _stored_utc_datetime(existing.created_at)
            if existing_created_at > cutoff:
                db.commit()
                return EmailQuotaReservationResult(
                    True,
                    reservation_attempt_count=existing.attempt_count,
                    reservation_status=existing.status,
                    reservation_is_new=False,
                )

            db.execute(
                update(reservation)
                .where(reservation.id == existing.id)
                .values(
                    status="reserved",
                    created_at=reserved_at,
                    updated_at=reserved_at,
                )
            )
            db.commit()
            return EmailQuotaReservationResult(
                True,
                reservation_attempt_count=existing.attempt_count,
                reservation_status="reserved",
                reservation_is_new=True,
            )

        active_reservations = (
            db.query(reservation)
            .filter(
                reservation.status.in_(("reserved", "consumed")),
                reservation.created_at > cutoff,
            )
            .all()
        )
        total_count = len(active_reservations)
        priority_count = sum(
            1 for item in active_reservations if item.priority == priority
        )
        error_code = None
        if total_count >= GMAIL_SMTP_MESSAGE_LIMIT:
            error_code = "gmail_smtp_rolling_24h_total_limit"
            blockers = active_reservations
        elif priority == "digest" and priority_count >= GMAIL_SMTP_DIGEST_LIMIT:
            error_code = "gmail_smtp_rolling_24h_digest_limit"
            blockers = [
                item for item in active_reservations if item.priority == "digest"
            ]
        elif (
            priority == "essential"
            and priority_count >= GMAIL_SMTP_ESSENTIAL_LIMIT
        ):
            error_code = "gmail_smtp_rolling_24h_essential_limit"
            blockers = [
                item
                for item in active_reservations
                if item.priority == "essential"
            ]
        else:
            blockers = []

        if error_code is not None:
            if not blockers:
                raise RuntimeError("The Gmail SMTP quota window has no expiry to schedule.")
            retry_at = min(
                _stored_utc_datetime(item.created_at) + GMAIL_SMTP_ROLLING_WINDOW
                for item in blockers
            )
            db.rollback()
            return EmailQuotaReservationResult(
                False,
                retry_at=retry_at,
                error_code=error_code,
            )

        reservation_id = db.execute(
            _insert_for_dialect(db, reservation.__table__)
            .values(
                delivery_id=delivery_id,
                attempt_count=attempt_count,
                priority=priority,
                status="reserved",
                created_at=reserved_at,
                updated_at=reserved_at,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    reservation.delivery_id,
                    reservation.attempt_count,
                ],
            )
            .returning(reservation.id)
        ).scalar_one_or_none()
        if reservation_id is None:
            existing = (
                db.query(reservation)
                .filter(
                    reservation.delivery_id == delivery_id,
                    reservation.attempt_count == attempt_count,
                )
                .with_for_update()
                .one()
            )
            if existing.status in {"reserved", "consumed"}:
                db.commit()
                return EmailQuotaReservationResult(
                    True,
                    reservation_attempt_count=existing.attempt_count,
                    reservation_status=existing.status,
                    reservation_is_new=False,
                )
            db.rollback()
            raise RuntimeError(
                "A released Gmail SMTP quota reservation cannot be reused."
            )

        db.commit()
        return EmailQuotaReservationResult(
            True,
            reservation_attempt_count=attempt_count,
            reservation_status="reserved",
            reservation_is_new=True,
        )
    except SQLAlchemyError:
        db.rollback()
        raise
    except (RuntimeError, ValueError):
        db.rollback()
        raise


def finalize_gmail_smtp_email_quota_reservation(
    db: Session,
    delivery_id: int,
    attempt_count: int,
    accepted: bool,
    now: datetime | None = None,
) -> bool:
    finalized_at = _utc_datetime(now)
    reservation = EmailGmailQuotaReservation
    try:
        current = (
            db.query(reservation)
            .filter(
                reservation.delivery_id == delivery_id,
                reservation.attempt_count == attempt_count,
            )
            .with_for_update()
            .one_or_none()
        )
        if current is None:
            db.commit()
            return False
        if current.status == "consumed" and accepted:
            db.commit()
            return True
        if current.status not in {"reserved", "consumed"}:
            db.commit()
            return False

        next_status = "consumed" if accepted else "released"
        changed = db.execute(
            update(reservation)
            .where(
                reservation.id == current.id,
                reservation.status.in_(("reserved", "consumed")),
            )
            .values(status=next_status, updated_at=finalized_at)
            .returning(reservation.id)
        ).scalar_one_or_none()
        if changed is None:
            db.rollback()
            return False

        db.commit()
        return True
    except SQLAlchemyError:
        db.rollback()
        raise


def finalize_resend_email_quota_reservation(
    db: Session,
    delivery_id: int,
    attempt_count: int,
    accepted: bool,
    now: datetime | None = None,
) -> bool:
    finalized_at = _utc_datetime(now)
    reservation = EmailResendQuotaReservation
    usage = EmailResendQuotaUsage
    try:
        current = (
            db.query(reservation)
            .filter(
                reservation.delivery_id == delivery_id,
                reservation.attempt_count == attempt_count,
            )
            .one_or_none()
        )
        if current is None:
            db.commit()
            return False
        if current.status == "consumed":
            db.commit()
            return True
        if current.status != "reserved":
            db.commit()
            return False

        buckets = db.execute(
            select(usage)
            .where(
                or_(
                    and_(
                        usage.period_type == "day",
                        usage.period_start == current.period_day,
                    ),
                    and_(
                        usage.period_type == "month",
                        usage.period_start == current.period_month,
                    ),
                ),
            )
            .order_by(usage.period_type, usage.period_start)
            .with_for_update()
        ).scalars().all()
        if len(buckets) != 2:
            raise RuntimeError("Email quota usage buckets are incomplete.")

        next_status = "consumed" if accepted else "released"
        changed = db.execute(
            update(reservation)
            .where(
                reservation.id == current.id,
                reservation.status == "reserved",
            )
            .values(status=next_status, updated_at=finalized_at)
            .returning(reservation.id)
        ).scalar_one_or_none()
        if changed is None:
            db.rollback()
            return False

        if not accepted:
            for bucket in buckets:
                count_conditions = [
                    usage.period_type == bucket.period_type,
                    usage.period_start == bucket.period_start,
                    usage.used_count > 0,
                ]
                values = {
                    "used_count": usage.used_count - 1,
                    "updated_at": finalized_at,
                }
                if current.priority == "digest":
                    count_conditions.append(usage.digest_count > 0)
                    values["digest_count"] = usage.digest_count - 1
                decremented = db.execute(
                    update(usage)
                    .where(*count_conditions)
                    .values(**values)
                    .returning(usage.period_start)
                ).scalar_one_or_none()
                if decremented is None:
                    raise RuntimeError("Email quota usage counters are inconsistent.")

        db.commit()
        return True
    except SQLAlchemyError:
        db.rollback()
        raise
    except RuntimeError:
        db.rollback()
        raise


def defer_email_delivery_for_quota(
    db: Session,
    claim: EmailDeliveryClaim,
    error_code: str,
    retry_at: datetime,
    now: datetime | None = None,
) -> bool:
    if not isinstance(error_code, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", error_code):
        raise ValueError("A safe error code of at most 100 characters is required.")
    deferred_at = _utc_datetime(now)
    next_attempt_at = _utc_datetime(retry_at)
    delivery = EmailDigestDelivery
    try:
        deferred = db.execute(
            update(delivery)
            .where(
                delivery.id == claim.delivery_id,
                delivery.status == "processing",
                delivery.claim_token == claim.claim_token,
                delivery.attempt_count == claim.attempt_count,
            )
            .values(
                status="failed",
                attempt_count=delivery.attempt_count - 1,
                claim_token=None,
                claim_expires_at=None,
                first_attempt_at=case(
                    (delivery.attempt_count <= 1, None),
                    else_=delivery.first_attempt_at,
                ),
                next_attempt_at=next_attempt_at,
                last_error_code=error_code,
                last_error_category="rate_limited",
                updated_at=deferred_at,
            )
            .returning(delivery.id)
        ).scalar_one_or_none()
        db.commit()
        return deferred is not None
    except SQLAlchemyError:
        db.rollback()
        raise


def _next_day_start(now: datetime) -> datetime:
    tomorrow = now.date() + timedelta(days=1)
    return datetime.combine(tomorrow, datetime.min.time(), timezone.utc)


def _next_month_start(now: datetime) -> datetime:
    if now.month == 12:
        next_month = date(now.year + 1, 1, 1)
    else:
        next_month = date(now.year, now.month + 1, 1)
    return datetime.combine(next_month, datetime.min.time(), timezone.utc)


def _insert_for_dialect(db: Session, table):
    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        return postgresql_insert(table)
    if dialect_name == "sqlite":
        return sqlite_insert(table)
    raise ValueError(f"Unsupported database dialect for email persistence: {dialect_name}")


def _stored_utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def get_or_create_email_preferences(
    db: Session,
    user_id: UUID,
) -> UserEmailPreference:
    table = UserEmailPreference.__table__
    statement = _insert_for_dialect(db, table).values(user_id=user_id)
    statement = statement.on_conflict_do_nothing(index_elements=[table.c.user_id])

    try:
        db.execute(statement)
        db.commit()
        return (
            db.query(UserEmailPreference)
            .filter(UserEmailPreference.user_id == user_id)
            .one()
        )
    except SQLAlchemyError:
        db.rollback()
        raise


def update_email_preferences(
    db: Session,
    user_id: UUID,
    daily_deadline_digest_enabled: bool,
    weekly_new_conference_digest_enabled: bool,
) -> UserEmailPreference:
    if type(daily_deadline_digest_enabled) is not bool:
        raise ValueError("Daily deadline digest preference must be a boolean.")
    if type(weekly_new_conference_digest_enabled) is not bool:
        raise ValueError("Weekly new-conference digest preference must be a boolean.")

    preferences = get_or_create_email_preferences(db, user_id)
    preferences.daily_deadline_digest_enabled = daily_deadline_digest_enabled
    preferences.weekly_new_conference_digest_enabled = weekly_new_conference_digest_enabled

    try:
        db.commit()
        db.refresh(preferences)
        return preferences
    except SQLAlchemyError:
        db.rollback()
        raise


def create_or_get_email_delivery(
    db: Session,
    user_id: UUID,
    stream_type: str,
    logical_key: str,
) -> EmailDigestDelivery:
    if stream_type not in EMAIL_STREAM_TYPES:
        raise ValueError(f"Unsupported email stream: {stream_type}")
    if not isinstance(logical_key, str) or not logical_key.strip():
        raise ValueError("A nonempty logical delivery key is required.")
    normalized_key = logical_key.strip()
    if len(normalized_key) > 255:
        raise ValueError("Logical delivery keys cannot exceed 255 characters.")

    table = EmailDigestDelivery.__table__
    statement = _insert_for_dialect(db, table).values(
        user_id=user_id,
        stream_type=stream_type,
        logical_key=normalized_key,
    )
    statement = statement.on_conflict_do_nothing(
        index_elements=[
            table.c.user_id,
            table.c.stream_type,
            table.c.logical_key,
        ],
    )

    try:
        db.execute(statement)
        db.commit()
        return (
            db.query(EmailDigestDelivery)
            .filter(
                EmailDigestDelivery.user_id == user_id,
                EmailDigestDelivery.stream_type == stream_type,
                EmailDigestDelivery.logical_key == normalized_key,
            )
            .one()
        )
    except SQLAlchemyError:
        db.rollback()
        raise


def claim_email_delivery(
    db: Session,
    delivery_id: int,
    now: datetime | None = None,
    lease_duration: timedelta = timedelta(minutes=5),
    max_attempts: int = MAX_EMAIL_DELIVERY_ATTEMPTS,
) -> EmailDeliveryClaim | None:
    if lease_duration <= timedelta(0):
        raise ValueError("Claim lease duration must be positive.")
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer.")
    claimed_at = _utc_datetime(now)
    claim_token = uuid4()
    delivery = EmailDigestDelivery
    eligible = and_(
        delivery.attempt_count < max_attempts,
        or_(
            delivery.status == "pending",
            and_(
                delivery.status == "failed",
                delivery.next_attempt_at.is_not(None),
                delivery.next_attempt_at <= claimed_at,
            ),
            and_(
                delivery.status == "processing",
                delivery.claim_expires_at.is_not(None),
                delivery.claim_expires_at <= claimed_at,
            ),
        ),
    )

    try:
        attempt_count = db.execute(
            update(delivery)
            .where(delivery.id == delivery_id, eligible)
            .values(
                status="processing",
                attempt_count=delivery.attempt_count + 1,
                claim_token=claim_token,
                claimed_at=claimed_at,
                claim_expires_at=claimed_at + lease_duration,
                first_attempt_at=func.coalesce(
                    delivery.first_attempt_at,
                    claimed_at,
                ),
                next_attempt_at=None,
                updated_at=claimed_at,
            )
            .execution_options(synchronize_session="fetch")
            .returning(delivery.attempt_count)
        ).scalar_one_or_none()
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    if attempt_count is None:
        return None
    return EmailDeliveryClaim(delivery_id, claim_token, attempt_count)


def store_email_retry_payload(
    db: Session,
    claim: EmailDeliveryClaim,
    encrypted_payload: str,
    now: datetime | None = None,
) -> bool:
    if not isinstance(encrypted_payload, str) or not encrypted_payload:
        raise ValueError("An encrypted retry payload is required.")
    stored_at = _utc_datetime(now)
    try:
        stored = db.execute(
            update(EmailDigestDelivery)
            .where(
                EmailDigestDelivery.id == claim.delivery_id,
                EmailDigestDelivery.status == "processing",
                EmailDigestDelivery.claim_token == claim.claim_token,
            )
            .values(
                retry_payload_encrypted=encrypted_payload,
                updated_at=stored_at,
            )
            .returning(EmailDigestDelivery.id)
        ).scalar_one_or_none()
        db.commit()
        return stored is not None
    except SQLAlchemyError:
        db.rollback()
        raise


def finalize_exhausted_email_delivery(
    db: Session,
    delivery_id: int,
    now: datetime | None = None,
    max_attempts: int = MAX_EMAIL_DELIVERY_ATTEMPTS,
) -> bool:
    finalized_at = _utc_datetime(now)
    delivery = EmailDigestDelivery
    exhausted = and_(
        delivery.attempt_count >= max_attempts,
        or_(
            and_(
                delivery.status == "failed",
                delivery.next_attempt_at.is_not(None),
                delivery.next_attempt_at <= finalized_at,
            ),
            and_(
                delivery.status == "processing",
                delivery.claim_expires_at.is_not(None),
                delivery.claim_expires_at <= finalized_at,
            ),
        ),
    )
    try:
        finalized = db.execute(
            update(delivery)
            .where(delivery.id == delivery_id, exhausted)
            .values(
                status="failed",
                claim_token=None,
                claim_expires_at=None,
                next_attempt_at=None,
                retry_payload_encrypted=None,
                last_error_code="max_attempts_exceeded",
                last_error_category="unknown",
                updated_at=finalized_at,
            )
            .returning(delivery.id)
        ).scalar_one_or_none()
        db.commit()
        return finalized is not None
    except SQLAlchemyError:
        db.rollback()
        raise


def _transition_claim(
    db: Session,
    claim: EmailDeliveryClaim,
    values: dict,
) -> bool:
    try:
        transitioned = db.execute(
            update(EmailDigestDelivery)
            .where(
                EmailDigestDelivery.id == claim.delivery_id,
                EmailDigestDelivery.status == "processing",
                EmailDigestDelivery.claim_token == claim.claim_token,
            )
            .values(**values)
            .returning(EmailDigestDelivery.id)
        ).scalar_one_or_none()
        db.commit()
        return transitioned is not None
    except SQLAlchemyError:
        db.rollback()
        raise


def mark_email_delivery_sent(
    db: Session,
    claim: EmailDeliveryClaim,
    provider_message_id: str | None = None,
    now: datetime | None = None,
) -> bool:
    if provider_message_id is not None and len(provider_message_id) > 255:
        raise ValueError("Provider message IDs cannot exceed 255 characters.")
    transitioned_at = _utc_datetime(now)
    return _transition_claim(
        db,
        claim,
        {
            "status": "sent",
            "sent_at": transitioned_at,
            "claim_token": None,
            "claim_expires_at": None,
            "next_attempt_at": None,
            "retry_payload_encrypted": None,
            "provider_message_id": provider_message_id,
            "last_error_code": None,
            "last_error_category": None,
            "updated_at": transitioned_at,
        },
    )


def mark_email_delivery_failed(
    db: Session,
    claim: EmailDeliveryClaim,
    error_code: str,
    error_category: str,
    retry_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    if not isinstance(error_code, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", error_code):
        raise ValueError("A safe error code of at most 100 characters is required.")
    if error_category not in EMAIL_ERROR_CATEGORIES:
        raise ValueError(f"Unsupported email error category: {error_category}")
    transitioned_at = _utc_datetime(now)
    next_attempt_at = _utc_datetime(retry_at) if retry_at is not None else None
    return _transition_claim(
        db,
        claim,
        {
            "status": "failed",
            "claim_token": None,
            "claim_expires_at": None,
            "next_attempt_at": next_attempt_at,
            "last_error_code": error_code.strip(),
            "last_error_category": error_category,
            "retry_payload_encrypted": (
                EmailDigestDelivery.retry_payload_encrypted
                if next_attempt_at is not None
                else None
            ),
            "updated_at": transitioned_at,
        },
    )
