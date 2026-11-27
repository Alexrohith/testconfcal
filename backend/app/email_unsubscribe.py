import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.conference import EmailUnsubscribeToken, UserEmailPreference


UnsubscribeStream = Literal[
    "daily_deadline_digest",
    "weekly_new_conference_digest",
]
UnsubscribeResult = Literal[
    "unsubscribed",
    "already_unsubscribed",
    "expired_or_invalid",
]

UNSUBSCRIBE_TOKEN_TTL = timedelta(days=365)
UNSUBSCRIBE_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")
_PREFERENCE_FIELDS = {
    "daily_deadline_digest": "daily_deadline_digest_enabled",
    "weekly_new_conference_digest": "weekly_new_conference_digest_enabled",
}


@dataclass(frozen=True)
class IssuedUnsubscribeToken:
    token: str = field(repr=False)
    token_hash: str = field(repr=False)
    expires_at: datetime


def hash_unsubscribe_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_unsubscribe_token(
    db: Session,
    user_id: UUID,
    stream_type: UnsubscribeStream,
    now: datetime | None = None,
    expires_in: timedelta = UNSUBSCRIBE_TOKEN_TTL,
) -> IssuedUnsubscribeToken:
    if stream_type not in _PREFERENCE_FIELDS:
        raise ValueError("Unsupported unsubscribe stream.")
    if expires_in <= timedelta(0):
        raise ValueError("Unsubscribe token expiry must be in the future.")

    issued_at = _aware_utc(now)
    token = secrets.token_urlsafe(32)
    token_hash = hash_unsubscribe_token(token)
    expires_at = issued_at + expires_in
    db.add(
        EmailUnsubscribeToken(
            user_id=user_id,
            stream_type=stream_type,
            token_hash=token_hash,
            expires_at=expires_at,
        )
    )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    return IssuedUnsubscribeToken(token, token_hash, expires_at)


def revoke_unsubscribe_token(
    db: Session,
    token_hash: str,
    now: datetime | None = None,
) -> bool:
    if (
        not isinstance(token_hash, str)
        or not re.fullmatch(r"[a-f0-9]{64}", token_hash)
    ):
        raise ValueError("A valid token hash is required.")
    revoked_at = _aware_utc(now)
    try:
        revoked = db.execute(
            update(EmailUnsubscribeToken)
            .where(
                EmailUnsubscribeToken.token_hash == token_hash,
                EmailUnsubscribeToken.revoked_at.is_(None),
            )
            .values(revoked_at=revoked_at)
            .returning(EmailUnsubscribeToken.id)
        ).scalar_one_or_none()
        db.commit()
        return revoked is not None
    except SQLAlchemyError:
        db.rollback()
        raise


def process_unsubscribe_token(
    db: Session,
    token: str,
    now: datetime | None = None,
) -> UnsubscribeResult:
    if not isinstance(token, str) or not UNSUBSCRIBE_TOKEN_PATTERN.fullmatch(token):
        return "expired_or_invalid"

    current_time = _aware_utc(now)
    token_hash = hash_unsubscribe_token(token)
    token_table = EmailUnsubscribeToken

    try:
        active_token = db.execute(
            update(token_table)
            .where(
                token_table.token_hash == token_hash,
                token_table.revoked_at.is_(None),
                token_table.expires_at > current_time,
            )
            .values(revoked_at=current_time)
            .returning(
                token_table.id,
                token_table.user_id,
                token_table.stream_type,
                token_table.token_hash,
            )
        ).one_or_none()

        if active_token is None:
            db.rollback()
            return _inactive_token_result(db, token_hash, current_time)

        if not hmac.compare_digest(active_token.token_hash, token_hash):
            db.rollback()
            return "expired_or_invalid"

        preference = (
            db.query(UserEmailPreference)
            .filter(UserEmailPreference.user_id == active_token.user_id)
            .with_for_update()
            .one_or_none()
        )
        if preference is None:
            preference = UserEmailPreference(user_id=active_token.user_id)
            db.add(preference)
            db.flush()

        preference_field = _PREFERENCE_FIELDS[active_token.stream_type]
        was_enabled = getattr(preference, preference_field) is True
        setattr(preference, preference_field, False)
        db.execute(
            update(token_table)
            .where(
                token_table.user_id == active_token.user_id,
                token_table.stream_type == active_token.stream_type,
                token_table.id != active_token.id,
                token_table.revoked_at.is_(None),
            )
            .values(revoked_at=current_time)
        )
        db.commit()
        return "unsubscribed" if was_enabled else "already_unsubscribed"
    except SQLAlchemyError:
        db.rollback()
        raise


def _inactive_token_result(
    db: Session,
    token_hash: str,
    now: datetime,
) -> UnsubscribeResult:
    token_record = (
        db.query(EmailUnsubscribeToken)
        .filter(EmailUnsubscribeToken.token_hash == token_hash)
        .one_or_none()
    )
    if token_record is None or not hmac.compare_digest(
        token_record.token_hash,
        token_hash,
    ):
        return "expired_or_invalid"
    if _stored_utc(token_record.expires_at) <= now:
        return "expired_or_invalid"
    if token_record.revoked_at is None:
        return "expired_or_invalid"

    preference_field = _PREFERENCE_FIELDS[token_record.stream_type]
    enabled = (
        db.query(getattr(UserEmailPreference, preference_field))
        .filter(UserEmailPreference.user_id == token_record.user_id)
        .scalar()
    )
    return "already_unsubscribed" if enabled is not True else "expired_or_invalid"


def _aware_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Unsubscribe timestamps must include a timezone.")
    return value.astimezone(timezone.utc)


def _stored_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
