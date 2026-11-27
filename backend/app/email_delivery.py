import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.conference import EmailDigestDelivery, UserEmailPreference


EMAIL_STREAM_TYPES = ("daily_deadline", "weekly_new_conference")
EMAIL_ERROR_CATEGORIES = ("transient", "rate_limited", "permanent", "unknown")
MAX_EMAIL_DELIVERY_ATTEMPTS = 6


@dataclass(frozen=True)
class EmailDeliveryClaim:
    delivery_id: int
    claim_token: UUID
    attempt_count: int


def _utc_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Email delivery timestamps must include a timezone.")
    return value.astimezone(timezone.utc)


def _insert_for_dialect(db: Session, table):
    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        return postgresql_insert(table)
    if dialect_name == "sqlite":
        return sqlite_insert(table)
    raise ValueError(f"Unsupported database dialect for email persistence: {dialect_name}")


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
