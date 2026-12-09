import hashlib
import json
import logging
import random
import smtplib
import ssl
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import requests
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import Text, Uuid, column, select, table
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import get_setting
from app.email_delivery import (
    EmailDeliveryClaim,
    EmailQuotaPriority,
    MAX_EMAIL_DELIVERY_ATTEMPTS,
    claim_email_delivery,
    create_or_get_email_delivery,
    defer_email_delivery_for_quota,
    finalize_gmail_smtp_email_quota_reservation,
    finalize_resend_email_quota_reservation,
    finalize_exhausted_email_delivery,
    mark_email_delivery_failed,
    mark_email_delivery_sent,
    reserve_gmail_smtp_email_quota,
    reserve_resend_email_quota,
    store_email_retry_payload,
)
from app.email_templates import (
    EmailConference,
    EmailTemplateContext,
    RenderedEmail,
    render_daily_deadline_digest,
    render_weekly_new_conference_digest,
)
from app.email_unsubscribe import (
    IssuedUnsubscribeToken,
    UnsubscribeStream,
    issue_unsubscribe_token,
    revoke_unsubscribe_token,
)
from app.models.conference import (
    EmailDigestDelivery,
    EmailUnsubscribeToken,
    UserEmailPreference,
)


RESEND_API_URL = "https://api.resend.com/emails"
RESEND_IDEMPOTENCY_RETRY_WINDOW = timedelta(hours=23)
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
_logger = logging.getLogger(__name__)
_PREFERENCE_FIELDS = {
    "daily_deadline": (
        "daily_deadline_digest_enabled",
        "daily_deadline_digest",
    ),
    "weekly_new_conference": (
        "weekly_new_conference_digest_enabled",
        "weekly_new_conference_digest",
    ),
}
_users = table(
    "users",
    column("id", Uuid(as_uuid=True)),
    column("email", Text),
)

DeliveryStatus = Literal[
    "sent",
    "already_sent",
    "in_progress",
    "retry_deferred",
    "retry_scheduled",
    "failed",
    "outcome_unknown",
]


class EmailConfigurationError(RuntimeError):
    pass


class EmailDeliveryOutcomeUnknown(RuntimeError):
    pass


class EmailRetryPayloadError(RuntimeError):
    pass


class _SMTPDeliveryFailure(RuntimeError):
    def __init__(
        self,
        error_code: str,
        error_category: str,
        retry: bool,
        uncertain: bool = False,
    ):
        super().__init__(error_code)
        self.error_code = error_code
        self.error_category = error_category
        self.retry = retry
        self.uncertain = uncertain


@dataclass(frozen=True)
class EmailDeliveryResult:
    delivery_id: int
    status: DeliveryStatus
    provider_message_id: str | None = None
    retry_at: datetime | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class _PreparedEmail:
    message: RenderedEmail
    list_unsubscribe_url: str | None = None
    unsubscribe_token_hash: str | None = None


class EmailDeliveryService:
    def __init__(
        self,
        db: Session,
        api_key: str | None = None,
        from_email: str | None = None,
        post: Callable[..., requests.Response] | None = None,
        request_timeout: tuple[float, float] = (5.0, 20.0),
        retry_base: timedelta = timedelta(minutes=5),
        retry_max: timedelta = timedelta(hours=6),
        claim_lease: timedelta = timedelta(minutes=5),
        retry_encryption_key: str | None = None,
        max_attempts: int = MAX_EMAIL_DELIVERY_ATTEMPTS,
        retry_encryption_previous_keys: Sequence[str] | None = None,
        provider: str | None = None,
        smtp_username: str | None = None,
        smtp_password: str | None = None,
        smtp_from_email: str | None = None,
    ):
        self._db = db
        configured_provider = (
            provider if provider is not None else get_setting("EMAIL_PROVIDER", "resend")
        )
        self._provider = configured_provider.strip().lower()
        if self._provider not in {"resend", "smtp"}:
            raise EmailConfigurationError("EMAIL_PROVIDER must be 'resend' or 'smtp'.")
        self._api_key = (
            api_key if api_key is not None else get_setting("RESEND_API_KEY", "")
        ).strip()
        self._resend_from_email = (
            from_email if from_email is not None else get_setting("RESEND_FROM_EMAIL", "")
        ).strip()
        self._smtp_username = (
            smtp_username
            if smtp_username is not None
            else get_setting("SMTP_USERNAME", "")
        ).strip()
        self._smtp_password = (
            smtp_password
            if smtp_password is not None
            else get_setting("SMTP_PASSWORD", "")
        )
        self._smtp_from_email = (
            smtp_from_email
            if smtp_from_email is not None
            else get_setting("SMTP_FROM_EMAIL", "")
        ).strip()
        self._smtp_host = SMTP_HOST
        self._smtp_port = SMTP_PORT
        self._smtp_use_tls = True
        self._post = post if post is not None else requests.post
        self._request_timeout = request_timeout
        self._retry_base = retry_base
        self._retry_max = retry_max
        self._claim_lease = claim_lease
        self._retry_encryption_key = (
            retry_encryption_key
            if retry_encryption_key is not None
            else get_setting("EMAIL_RETRY_ENCRYPTION_KEY", "")
        ).strip()
        previous_keys = (
            retry_encryption_previous_keys
            if retry_encryption_previous_keys is not None
            else get_setting("EMAIL_RETRY_ENCRYPTION_PREVIOUS_KEYS", "").split(",")
        )
        self._retry_encryption_previous_keys = tuple(
            key.strip() for key in previous_keys if key.strip()
        )
        self._max_attempts = max_attempts

        if retry_base <= timedelta(0) or retry_max < retry_base:
            raise ValueError(
                "Retry delays must be positive and retry_max must be >= retry_base."
            )
        if claim_lease <= timedelta(0):
            raise ValueError("Claim lease must be positive.")
        if any(value <= 0 for value in request_timeout):
            raise ValueError("Request timeouts must be positive.")
        if (
            isinstance(max_attempts, bool)
            or not isinstance(max_attempts, int)
            or max_attempts < 1
        ):
            raise ValueError("max_attempts must be a positive integer.")

    def send_daily_deadline_digest(
        self,
        user_id: UUID,
        recipient_email: str,
        logical_key: str,
        context: EmailTemplateContext,
        conferences: Sequence[EmailConference],
        now: datetime | None = None,
    ) -> EmailDeliveryResult:
        return self._send_digest_email(
            user_id,
            recipient_email,
            "daily_deadline",
            "daily_deadline_digest",
            logical_key,
            context,
            lambda digest_context: render_daily_deadline_digest(
                digest_context,
                conferences,
            ),
            now,
        )

    def send_weekly_new_conference_digest(
        self,
        user_id: UUID,
        recipient_email: str,
        logical_key: str,
        context: EmailTemplateContext,
        conferences: Sequence[EmailConference],
        now: datetime | None = None,
    ) -> EmailDeliveryResult:
        return self._send_digest_email(
            user_id,
            recipient_email,
            "weekly_new_conference",
            "weekly_new_conference_digest",
            logical_key,
            context,
            lambda digest_context: render_weekly_new_conference_digest(
                digest_context,
                conferences,
            ),
            now,
        )

    def send_rendered_email(
        self,
        user_id: UUID,
        recipient_email: str,
        stream_type: str,
        logical_key: str,
        message: RenderedEmail,
        now: datetime | None = None,
        quota_priority: EmailQuotaPriority = "essential",
    ) -> EmailDeliveryResult:
        def prepare(current_time: datetime) -> _PreparedEmail:
            _utc_datetime(current_time)
            return _PreparedEmail(message)

        return self._send(
            user_id,
            recipient_email,
            stream_type,
            logical_key,
            prepare,
            now,
            quota_priority=quota_priority,
        )

    def _send_digest_email(
        self,
        user_id: UUID,
        recipient_email: str,
        delivery_stream: str,
        unsubscribe_stream: UnsubscribeStream,
        logical_key: str,
        context: EmailTemplateContext,
        render: Callable[[EmailTemplateContext], RenderedEmail],
        now: datetime | None,
    ) -> EmailDeliveryResult:
        app_origin = _canonical_app_origin(context.app_url)

        def prepare(current_time: datetime) -> _PreparedEmail:
            issued_token = issue_unsubscribe_token(
                self._db,
                user_id,
                unsubscribe_stream,
                now=current_time,
            )
            visible_url, one_click_url = _unsubscribe_urls(
                app_origin,
                issued_token,
            )
            try:
                message = render(
                    replace(context, unsubscribe_url=visible_url),
                )
            except (OSError, ValueError):
                revoke_unsubscribe_token(
                    self._db,
                    issued_token.token_hash,
                    now=current_time,
                )
                raise
            return _PreparedEmail(
                message,
                list_unsubscribe_url=one_click_url,
                unsubscribe_token_hash=issued_token.token_hash,
            )

        return self._send(
            user_id,
            recipient_email,
            delivery_stream,
            logical_key,
            prepare,
            now,
            quota_priority="digest",
        )

    def _send(
        self,
        user_id: UUID,
        recipient_email: str,
        stream_type: str,
        logical_key: str,
        prepare: Callable[[datetime], _PreparedEmail],
        now: datetime | None,
        quota_priority: EmailQuotaPriority = "essential",
    ) -> EmailDeliveryResult:
        if quota_priority not in {"digest", "essential"}:
            raise ValueError("Unsupported email quota priority.")
        self._ensure_configuration(self._provider)
        if (
            not isinstance(recipient_email, str)
            or not recipient_email.strip()
            or any(char.isspace() for char in recipient_email)
        ):
            raise ValueError("A valid recipient email address is required.")

        current_time = _utc_datetime(now)
        delivery = create_or_get_email_delivery(
            self._db,
            user_id,
            stream_type,
            logical_key,
        )
        return self._deliver_delivery(
            delivery,
            prepare,
            current_time,
            initial_recipient_email=recipient_email.strip(),
            quota_priority=quota_priority,
        )

    def retry_delivery(
        self,
        delivery_id: int,
        now: datetime | None = None,
    ) -> EmailDeliveryResult:
        self._retry_cipher()
        current_time = _utc_datetime(now)
        delivery = self._db.get(EmailDigestDelivery, delivery_id)
        if delivery is None:
            return EmailDeliveryResult(
                delivery_id,
                "failed",
                error_code="delivery_not_found",
            )
        self._db.refresh(delivery)
        if delivery.status == "sent":
            return EmailDeliveryResult(
                delivery.id,
                "already_sent",
                delivery.provider_message_id,
            )
        if delivery.attempt_count >= self._max_attempts:
            finalized = finalize_exhausted_email_delivery(
                self._db,
                delivery.id,
                now=current_time,
                max_attempts=self._max_attempts,
            )
            if finalized:
                return EmailDeliveryResult(
                    delivery.id,
                    "failed",
                    error_code="max_attempts_exceeded",
                )
            self._db.refresh(delivery)
        if delivery.status == "failed" and delivery.next_attempt_at is not None:
            if _stored_utc(delivery.next_attempt_at) > current_time:
                return EmailDeliveryResult(
                    delivery.id,
                    "retry_deferred",
                    retry_at=_stored_utc(delivery.next_attempt_at),
                    error_code=delivery.last_error_code,
                )
        return self._deliver_delivery(delivery, None, current_time)

    def _deliver_delivery(
        self,
        delivery: EmailDigestDelivery,
        prepare: Callable[[datetime], _PreparedEmail] | None,
        current_time: datetime,
        initial_recipient_email: str | None = None,
        quota_priority: EmailQuotaPriority = "essential",
    ) -> EmailDeliveryResult:
        if delivery.status == "sent":
            return EmailDeliveryResult(
                delivery.id,
                "already_sent",
                delivery.provider_message_id,
            )

        expired_processing_claim = (
            delivery.status == "processing"
            and delivery.claim_expires_at is not None
            and _stored_utc(delivery.claim_expires_at) <= current_time
        )
        provider_for_delivery = self._provider
        if delivery.retry_payload_encrypted:
            try:
                pending_snapshot = self._decrypt_retry_payload(delivery)
                provider_for_delivery = _snapshot_provider(pending_snapshot)
            except EmailRetryPayloadError:
                pass
        self._ensure_configuration(provider_for_delivery)

        claim = claim_email_delivery(
            self._db,
            delivery.id,
            now=current_time,
            lease_duration=self._claim_lease,
            max_attempts=self._max_attempts,
        )
        if claim is None:
            self._db.refresh(delivery)
            if delivery.status == "sent":
                return EmailDeliveryResult(
                    delivery.id,
                    "already_sent",
                    delivery.provider_message_id,
                )
            if delivery.status == "processing":
                return EmailDeliveryResult(delivery.id, "in_progress")
            if delivery.status == "failed" and delivery.next_attempt_at is not None:
                return EmailDeliveryResult(
                    delivery.id,
                    "retry_deferred",
                    retry_at=delivery.next_attempt_at,
                    error_code=delivery.last_error_code,
                )
            return EmailDeliveryResult(
                delivery.id,
                "failed",
                error_code=delivery.last_error_code,
            )

        self._db.refresh(delivery)
        if claim.attempt_count > 1 or delivery.retry_payload_encrypted:
            try:
                snapshot = self._decrypt_retry_payload(delivery)
                provider = _snapshot_provider(snapshot)
                quota_priority = _snapshot_quota_priority(snapshot)
            except EmailRetryPayloadError:
                return self._record_failure(
                    delivery.id,
                    claim,
                    "retry_payload_unavailable",
                    "unknown",
                    current_time,
                    retry=False,
                    uncertain=True,
                )
            token_hash = snapshot.get("unsubscribe_token_hash")
            if expired_processing_claim and provider == "smtp":
                return self._record_failure(
                    delivery.id,
                    claim,
                    "smtp_expired_processing_outcome_unknown",
                    "unknown",
                    current_time,
                    retry=False,
                    uncertain=True,
                    unsubscribe_token_hash=token_hash,
                    provider=provider,
                )
            if provider == "resend" and _idempotency_window_expired(
                delivery.first_attempt_at,
                current_time,
            ):
                return self._record_failure(
                    delivery.id,
                    claim,
                    "resend_idempotency_window_expired",
                    "unknown",
                    current_time,
                    retry=False,
                    uncertain=True,
                    provider=provider,
                )
            eligible, ineligible_reason = self._retry_is_allowed(
                delivery,
                snapshot,
                current_time,
            )
            if not eligible:
                return self._record_failure(
                    delivery.id,
                    claim,
                    ineligible_reason,
                    "permanent",
                    current_time,
                    retry=False,
                    uncertain=False,
                    unsubscribe_token_hash=snapshot.get("unsubscribe_token_hash"),
                    provider=provider,
                )
            payload = snapshot["payload"]
            smtp_message_id = snapshot.get("smtp_message_id")
        else:
            provider = self._provider
            if prepare is None:
                return self._record_failure(
                    delivery.id,
                    claim,
                    "retry_payload_unavailable",
                    "unknown",
                    current_time,
                    retry=False,
                    uncertain=True,
                )
            if initial_recipient_email is None:
                return self._record_failure(
                    delivery.id,
                    claim,
                    "retry_payload_unavailable",
                    "unknown",
                    current_time,
                    retry=False,
                    uncertain=True,
                )
            prepared: _PreparedEmail | None = None
            try:
                prepared = prepare(current_time)
            except SQLAlchemyError:
                return self._record_failure(
                    delivery.id,
                    claim,
                    "unsubscribe_token_persistence_failed",
                    "transient",
                    current_time,
                    retry=False,
                    uncertain=False,
                )
            except (OSError, ValueError):
                return self._record_failure(
                    delivery.id,
                    claim,
                    "email_template_render_failed",
                    "permanent",
                    current_time,
                    retry=False,
                    uncertain=False,
                    unsubscribe_token_hash=(
                        prepared.unsubscribe_token_hash
                        if prepared is not None
                        else None
                    ),
                )

            token_hash = prepared.unsubscribe_token_hash
            payload = {
                "from": self._from_email_for(provider),
                "to": [initial_recipient_email],
                "subject": prepared.message.subject,
                "html": prepared.message.html,
                "text": prepared.message.text,
            }
            if prepared.list_unsubscribe_url is not None:
                payload["headers"] = {
                    "List-Unsubscribe": f"<{prepared.list_unsubscribe_url}>",
                    "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                }
            smtp_message_id = make_msgid() if provider == "smtp" else None
            snapshot = {
                "version": 1,
                "provider": provider,
                "quota_priority": quota_priority,
                "smtp_message_id": smtp_message_id,
                "user_id": str(delivery.user_id),
                "stream_type": delivery.stream_type,
                "logical_key": delivery.logical_key,
                "payload": payload,
                "unsubscribe_token_hash": prepared.unsubscribe_token_hash,
            }
            try:
                encrypted_payload = self._retry_cipher().encrypt(
                    json.dumps(
                        snapshot,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                ).decode("ascii")
                stored = store_email_retry_payload(
                    self._db,
                    claim,
                    encrypted_payload,
                    now=current_time,
                )
            except (SQLAlchemyError, TypeError, ValueError):
                return self._record_failure(
                    delivery.id,
                    claim,
                    "retry_payload_persistence_failed",
                    "unknown",
                    current_time,
                    retry=False,
                    uncertain=False,
                    unsubscribe_token_hash=prepared.unsubscribe_token_hash,
                    provider=provider,
                )
            if not stored:
                return EmailDeliveryResult(
                    delivery.id,
                    "outcome_unknown",
                    error_code="delivery_claim_lost_before_send",
                )

        if provider == "smtp":
            quota_reservation = reserve_gmail_smtp_email_quota(
                self._db,
                delivery.id,
                claim.attempt_count,
                quota_priority,
                now=current_time,
            )
            if not quota_reservation.allowed:
                if (
                    quota_reservation.retry_at is None
                    or quota_reservation.error_code is None
                ):
                    raise RuntimeError(
                        "A denied Gmail SMTP quota reservation needs a retry time."
                    )
                deferred = defer_email_delivery_for_quota(
                    self._db,
                    claim,
                    quota_reservation.error_code,
                    quota_reservation.retry_at,
                    now=current_time,
                )
                if not deferred:
                    return EmailDeliveryResult(
                        delivery.id,
                        "outcome_unknown",
                        error_code="delivery_claim_lost_during_quota_deferral",
                    )
                return EmailDeliveryResult(
                    delivery.id,
                    "retry_scheduled",
                    retry_at=quota_reservation.retry_at,
                    error_code=quota_reservation.error_code,
                )

            quota_attempt_count = quota_reservation.reservation_attempt_count
            if (
                quota_attempt_count is None
                or quota_reservation.reservation_status
                not in {"reserved", "consumed"}
            ):
                raise RuntimeError(
                    "An allowed Gmail SMTP submission needs a quota reservation."
                )
            try:
                provider_message_id = self._send_smtp_message(
                    payload,
                    smtp_message_id,
                    before_submission=lambda: self._finalize_gmail_smtp_quota_reservation(
                        delivery.id,
                        quota_attempt_count,
                        accepted=True,
                    ),
                )
            except _SMTPDeliveryFailure as failure:
                if failure.uncertain or quota_reservation.reservation_is_new:
                    self._finalize_gmail_smtp_quota_reservation(
                        delivery.id,
                        quota_attempt_count,
                        accepted=failure.uncertain,
                    )
                return self._record_failure(
                    delivery.id,
                    claim,
                    failure.error_code,
                    failure.error_category,
                    current_time,
                    retry=failure.retry,
                    uncertain=failure.uncertain,
                    unsubscribe_token_hash=token_hash,
                    provider=provider,
                )
            self._finalize_gmail_smtp_quota_reservation(
                delivery.id,
                quota_attempt_count,
                accepted=True,
            )
            return self._record_accepted_delivery(
                delivery.id,
                claim,
                provider_message_id,
                current_time,
                provider_name="Gmail SMTP",
            )

        quota_reservation = reserve_resend_email_quota(
            self._db,
            delivery.id,
            claim.attempt_count,
            quota_priority,
            now=_current_quota_time(),
        )
        if not quota_reservation.allowed:
            if quota_reservation.retry_at is None or quota_reservation.error_code is None:
                raise RuntimeError("A denied Resend quota reservation needs a retry time.")
            deferred = defer_email_delivery_for_quota(
                self._db,
                claim,
                quota_reservation.error_code,
                quota_reservation.retry_at,
                now=current_time,
            )
            if not deferred:
                return EmailDeliveryResult(
                    delivery.id,
                    "outcome_unknown",
                    error_code="delivery_claim_lost_during_quota_deferral",
                )
            return EmailDeliveryResult(
                delivery.id,
                "retry_scheduled",
                retry_at=quota_reservation.retry_at,
                error_code=quota_reservation.error_code,
            )

        quota_attempt_count = quota_reservation.reservation_attempt_count
        quota_reservation_needs_finalization = (
            quota_reservation.reservation_status == "reserved"
        )
        if (
            quota_attempt_count is None
            or quota_reservation.reservation_status not in {"reserved", "consumed"}
        ):
            raise RuntimeError("An allowed Resend submission needs a quota reservation.")

        idempotency_key = _idempotency_key(
            delivery.user_id,
            delivery.stream_type,
            delivery.logical_key,
        )
        try:
            response = self._post(
                RESEND_API_URL,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                    "Idempotency-Key": idempotency_key,
                },
                json=payload,
                timeout=self._request_timeout,
                allow_redirects=False,
            )
        except requests.RequestException:
            if quota_reservation_needs_finalization:
                self._finalize_quota_reservation(
                    delivery.id,
                    claim,
                    accepted=True,
                    attempt_count=quota_attempt_count,
                )
            return self._record_failure(
                delivery.id,
                claim,
                "resend_request_uncertain",
                "unknown",
                current_time,
                retry=True,
                uncertain=True,
                unsubscribe_token_hash=token_hash,
                provider=provider,
            )

        status_code = response.status_code
        if 200 <= status_code < 300:
            provider_message_id = _provider_message_id(response)
            if provider_message_id is None:
                if quota_reservation_needs_finalization:
                    self._finalize_quota_reservation(
                        delivery.id,
                        claim,
                        accepted=True,
                        attempt_count=quota_attempt_count,
                    )
                return self._record_failure(
                    delivery.id,
                    claim,
                    "resend_response_unconfirmed",
                    "unknown",
                    current_time,
                    retry=True,
                    uncertain=True,
                    unsubscribe_token_hash=token_hash,
                    provider=provider,
                )
            return self._record_accepted_delivery(
                delivery.id,
                claim,
                provider_message_id=provider_message_id,
                now=current_time,
                provider_name="Resend",
                quota_attempt_count=(
                    quota_attempt_count
                    if quota_reservation_needs_finalization
                    else None
                ),
            )

        if status_code == 429:
            if quota_reservation_needs_finalization:
                self._finalize_quota_reservation(
                    delivery.id,
                    claim,
                    accepted=False,
                    attempt_count=quota_attempt_count,
                )
            return self._record_failure(
                delivery.id,
                claim,
                "resend_http_429",
                "rate_limited",
                current_time,
                retry=True,
                uncertain=False,
                unsubscribe_token_hash=token_hash,
                provider=provider,
            )
        if status_code == 408 or status_code >= 500:
            if quota_reservation_needs_finalization:
                self._finalize_quota_reservation(
                    delivery.id,
                    claim,
                    accepted=True,
                    attempt_count=quota_attempt_count,
                )
            return self._record_failure(
                delivery.id,
                claim,
                f"resend_http_{status_code}",
                "unknown",
                current_time,
                retry=True,
                uncertain=True,
                unsubscribe_token_hash=token_hash,
                provider=provider,
            )
        if quota_reservation_needs_finalization:
            self._finalize_quota_reservation(
                delivery.id,
                claim,
                accepted=False,
                attempt_count=quota_attempt_count,
            )
        return self._record_failure(
            delivery.id,
            claim,
            f"resend_http_{status_code}",
            "permanent",
            current_time,
            retry=False,
            uncertain=False,
            unsubscribe_token_hash=token_hash,
            provider=provider,
        )

    def _record_accepted_delivery(
        self,
        delivery_id: int,
        claim: EmailDeliveryClaim,
        provider_message_id: str,
        now: datetime,
        provider_name: str,
        quota_attempt_count: int | None = None,
    ) -> EmailDeliveryResult:
        try:
            if quota_attempt_count is not None:
                self._finalize_quota_reservation(
                    delivery_id,
                    claim,
                    accepted=True,
                    attempt_count=quota_attempt_count,
                )
            recorded = mark_email_delivery_sent(
                self._db,
                claim,
                provider_message_id=provider_message_id,
                now=now,
            )
        except SQLAlchemyError:
            raise EmailDeliveryOutcomeUnknown(
                f"{provider_name} accepted the email, but the ledger or quota update failed. "
                "Retry only with the same logical delivery key.",
            ) from None
        if not recorded:
            return EmailDeliveryResult(
                delivery_id,
                "outcome_unknown",
                error_code="delivery_claim_lost_after_acceptance",
            )
        return EmailDeliveryResult(
            delivery_id,
            "sent",
            provider_message_id=provider_message_id,
        )

    def _finalize_quota_reservation(
        self,
        delivery_id: int,
        claim: EmailDeliveryClaim,
        accepted: bool,
        attempt_count: int | None = None,
    ) -> None:
        finalized = finalize_resend_email_quota_reservation(
            self._db,
            delivery_id,
            attempt_count or claim.attempt_count,
            accepted=accepted,
        )
        if not finalized:
            raise RuntimeError("The Resend quota reservation could not be finalized.")

    def _finalize_gmail_smtp_quota_reservation(
        self,
        delivery_id: int,
        attempt_count: int,
        accepted: bool,
    ) -> None:
        finalized = finalize_gmail_smtp_email_quota_reservation(
            self._db,
            delivery_id,
            attempt_count,
            accepted=accepted,
        )
        if not finalized:
            raise RuntimeError(
                "The Gmail SMTP quota reservation could not be finalized."
            )

    def _from_email_for(self, provider: str) -> str:
        return self._smtp_from_email if provider == "smtp" else self._resend_from_email

    def _ensure_configuration(self, provider: str) -> None:
        if provider == "resend" and (
            not self._api_key or not self._resend_from_email
        ):
            raise EmailConfigurationError("Resend email delivery is not configured.")
        if provider == "smtp":
            self._configure_smtp_transport()
            if (
                not self._smtp_username
                or not self._smtp_password
                or not self._smtp_from_email
            ):
                raise EmailConfigurationError("SMTP email delivery is not configured.")
        self._retry_cipher()

    def _configure_smtp_transport(self) -> None:
        host = get_setting("SMTP_HOST", SMTP_HOST).strip()
        port_value = get_setting("SMTP_PORT", str(SMTP_PORT)).strip()
        use_tls_value = get_setting("SMTP_USE_TLS", "true").strip().lower()
        if not host:
            raise EmailConfigurationError("SMTP_HOST must not be empty.")
        try:
            port = int(port_value)
        except ValueError:
            raise EmailConfigurationError(
                "SMTP_PORT must be an integer from 1 to 65535."
            ) from None
        if not 1 <= port <= 65535:
            raise EmailConfigurationError(
                "SMTP_PORT must be an integer from 1 to 65535."
            )
        if use_tls_value not in {"true", "false"}:
            raise EmailConfigurationError(
                "SMTP_USE_TLS must be 'true' or 'false'."
            )
        if use_tls_value != "true":
            raise EmailConfigurationError(
                "SMTP_USE_TLS must be true for Gmail SMTP."
            )

        self._smtp_host = host
        self._smtp_port = port
        self._smtp_use_tls = True

    def _send_smtp_message(
        self,
        payload: dict,
        message_id: str | None,
        before_submission: Callable[[], None] | None = None,
    ) -> str:
        message = EmailMessage()
        message["From"] = payload["from"]
        message["To"] = payload["to"][0]
        message["Subject"] = payload["subject"]
        message["Message-ID"] = message_id or make_msgid()
        message.set_content(payload["text"])
        message.add_alternative(payload["html"], subtype="html")
        for header_name, header_value in payload.get("headers", {}).items():
            message[header_name] = header_value

        smtp = None
        submission_started = False
        try:
            smtp = smtplib.SMTP(
                self._smtp_host,
                self._smtp_port,
                timeout=self._request_timeout[1],
            )
            smtp.ehlo()
            if self._smtp_use_tls:
                smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
            smtp.login(self._smtp_username, self._smtp_password)
            if before_submission is not None:
                before_submission()
            submission_started = True
            refused_recipients = smtp.send_message(
                message,
                from_addr=payload["from"],
                to_addrs=payload["to"],
            )
            if refused_recipients:
                failure = _smtp_refusal_failure(refused_recipients)
                raise failure
        except smtplib.SMTPAuthenticationError:
            raise _SMTPDeliveryFailure(
                "smtp_authentication_failed",
                "permanent",
                retry=False,
            ) from None
        except smtplib.SMTPRecipientsRefused as exc:
            raise _smtp_refusal_failure(exc.recipients) from None
        except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
            raise _smtp_response_failure(exc.smtp_code) from None
        except smtplib.SMTPResponseException as exc:
            raise _smtp_response_failure(exc.smtp_code) from None
        except (smtplib.SMTPServerDisconnected, OSError, TimeoutError):
            if submission_started:
                raise _SMTPDeliveryFailure(
                    "smtp_delivery_uncertain",
                    "unknown",
                    retry=False,
                    uncertain=True,
                ) from None
            raise _SMTPDeliveryFailure(
                "smtp_connection_failed",
                "transient",
                retry=True,
            ) from None
        except _SMTPDeliveryFailure:
            raise
        except smtplib.SMTPException:
            if submission_started:
                raise _SMTPDeliveryFailure(
                    "smtp_delivery_uncertain",
                    "unknown",
                    retry=False,
                    uncertain=True,
                ) from None
            raise _SMTPDeliveryFailure(
                "smtp_protocol_failed",
                "permanent",
                retry=False,
            ) from None
        finally:
            if smtp is not None:
                try:
                    smtp.close()
                except OSError:
                    _logger.warning("SMTP connection close failed")
        return str(message["Message-ID"])

    def _retry_cipher(self) -> MultiFernet:
        if not self._retry_encryption_key:
            raise EmailConfigurationError(
                "Email retry payload encryption is not configured.",
            )
        try:
            keys = (
                self._retry_encryption_key,
                *self._retry_encryption_previous_keys,
            )
            return MultiFernet(
                [Fernet(key.encode("ascii")) for key in keys],
            )
        except (UnicodeEncodeError, ValueError, TypeError):
            raise EmailConfigurationError(
                "Email retry payload encryption is not configured correctly.",
            ) from None

    def _decrypt_retry_payload(
        self,
        delivery: EmailDigestDelivery,
    ) -> dict:
        if not delivery.retry_payload_encrypted:
            raise EmailRetryPayloadError("Retry payload is unavailable.")
        try:
            snapshot = json.loads(
                self._retry_cipher().decrypt(
                    delivery.retry_payload_encrypted.encode("ascii"),
                ).decode("utf-8"),
            )
        except (InvalidToken, UnicodeDecodeError, ValueError, TypeError):
            raise EmailRetryPayloadError("Retry payload is unavailable.") from None
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("version") != 1
            or snapshot.get("user_id") != str(delivery.user_id)
            or snapshot.get("stream_type") != delivery.stream_type
            or snapshot.get("logical_key") != delivery.logical_key
            or not isinstance(snapshot.get("payload"), dict)
        ):
            raise EmailRetryPayloadError("Retry payload is unavailable.")
        return snapshot

    def _retry_is_allowed(
        self,
        delivery: EmailDigestDelivery,
        snapshot: dict,
        now: datetime,
    ) -> tuple[bool, str]:
        preference_config = _PREFERENCE_FIELDS.get(delivery.stream_type)
        if preference_config is None and delivery.stream_type != "transactional":
            return False, "unsupported_email_stream"
        unsubscribe_stream = None
        if preference_config is not None:
            preference_field, unsubscribe_stream = preference_config
            enabled = (
                self._db.query(getattr(UserEmailPreference, preference_field))
                .filter(UserEmailPreference.user_id == delivery.user_id)
                .scalar()
            )
            if enabled is not True:
                self._db.commit()
                return False, "email_preference_disabled"

        payload = snapshot["payload"]
        recipients = payload.get("to")
        if not isinstance(recipients, list) or len(recipients) != 1:
            self._db.commit()
            return False, "retry_payload_unavailable"
        stored_email = recipients[0]
        current_email = self._db.execute(
            select(_users.c.email).where(_users.c.id == delivery.user_id),
        ).scalar_one_or_none()
        if (
            not isinstance(stored_email, str)
            or not isinstance(current_email, str)
            or stored_email.strip().casefold() != current_email.strip().casefold()
        ):
            self._db.commit()
            return False, "recipient_changed"

        token_hash = snapshot.get("unsubscribe_token_hash")
        if token_hash is not None:
            if unsubscribe_stream is None:
                self._db.commit()
                return False, "retry_payload_unavailable"
            active_token = (
                self._db.query(EmailUnsubscribeToken.id)
                .filter(
                    EmailUnsubscribeToken.user_id == delivery.user_id,
                    EmailUnsubscribeToken.stream_type == unsubscribe_stream,
                    EmailUnsubscribeToken.token_hash == token_hash,
                    EmailUnsubscribeToken.revoked_at.is_(None),
                    EmailUnsubscribeToken.expires_at > now,
                )
                .scalar()
            )
            if active_token is None:
                self._db.commit()
                return False, "unsubscribe_token_inactive"
        elif delivery.stream_type in _PREFERENCE_FIELDS:
            self._db.commit()
            return False, "retry_payload_unavailable"
        self._db.commit()
        return True, ""

    def _revoke_token_hash(
        self,
        token_hash: str | None,
        now: datetime,
    ) -> None:
        if token_hash is not None:
            revoke_unsubscribe_token(
                self._db,
                token_hash,
                now=now,
            )

    def _record_failure(
        self,
        delivery_id: int,
        claim: EmailDeliveryClaim,
        error_code: str,
        error_category: str,
        now: datetime,
        retry: bool,
        uncertain: bool,
        unsubscribe_token_hash: str | None = None,
        provider: str = "resend",
    ) -> EmailDeliveryResult:
        should_retry = retry and claim.attempt_count < self._max_attempts
        retry_at = None
        if should_retry:
            delivery = self._db.get(EmailDigestDelivery, delivery_id)
            first_attempt_at = (
                _stored_utc(delivery.first_attempt_at)
                if delivery is not None and delivery.first_attempt_at is not None
                else None
            )
            if first_attempt_at is None:
                should_retry = False
                uncertain = True
            else:
                proposed_retry_at = _retry_at(
                    now,
                    claim.attempt_count,
                    self._retry_base,
                    self._retry_max,
                )
                if (
                    provider == "resend"
                    and proposed_retry_at
                    >= first_attempt_at + RESEND_IDEMPOTENCY_RETRY_WINDOW
                ):
                    should_retry = False
                    uncertain = True
                else:
                    retry_at = proposed_retry_at
        transitioned = mark_email_delivery_failed(
            self._db,
            claim,
            error_code=error_code,
            error_category=error_category,
            retry_at=retry_at,
            now=now,
        )
        if not transitioned:
            return EmailDeliveryResult(
                delivery_id,
                "outcome_unknown",
                error_code="delivery_claim_lost",
            )
        if not should_retry and not uncertain:
            self._revoke_token_hash(unsubscribe_token_hash, now)
        return EmailDeliveryResult(
            delivery_id,
            (
                "outcome_unknown"
                if uncertain
                else ("retry_scheduled" if should_retry else "failed")
            ),
            retry_at=retry_at,
            error_code=error_code,
        )


class ResendEmailDeliveryService(EmailDeliveryService):
    def __init__(self, db: Session, *args, **kwargs):
        kwargs["provider"] = "resend"
        super().__init__(db, *args, **kwargs)


def create_email_delivery_service(db: Session) -> EmailDeliveryService:
    provider = get_setting("EMAIL_PROVIDER", "resend").strip().lower() or "resend"
    return EmailDeliveryService(db, provider=provider)


def _snapshot_provider(snapshot: dict) -> str:
    provider = snapshot.get("provider", "resend")
    if not isinstance(provider, str) or provider not in {"resend", "smtp"}:
        raise EmailRetryPayloadError("Retry payload is unavailable.")
    return provider


def _snapshot_quota_priority(snapshot: dict) -> EmailQuotaPriority:
    priority = snapshot.get("quota_priority", "digest")
    if not isinstance(priority, str) or priority not in {"digest", "essential"}:
        raise EmailRetryPayloadError("Retry payload is unavailable.")
    return priority


def _smtp_response_failure(status_code: int) -> _SMTPDeliveryFailure:
    if 400 <= status_code < 500:
        return _SMTPDeliveryFailure(
            f"smtp_rejected_{status_code}",
            "transient",
            retry=True,
        )
    return _SMTPDeliveryFailure(
        f"smtp_rejected_{status_code}",
        "permanent",
        retry=False,
    )


def _smtp_refusal_failure(refused_recipients: dict) -> _SMTPDeliveryFailure:
    for refusal in refused_recipients.values():
        if isinstance(refusal, tuple) and refusal:
            status_code = refusal[0]
            if isinstance(status_code, int):
                return _smtp_response_failure(status_code)
    return _smtp_response_failure(550)


def _utc_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Email delivery timestamps must include a timezone.")
    return value.astimezone(timezone.utc)


def _current_quota_time() -> datetime:
    return datetime.now(timezone.utc)


def _canonical_app_origin(app_url: str) -> str:
    if not isinstance(app_url, str) or not app_url.strip():
        raise ValueError("A canonical HTTPS application origin is required.")
    try:
        parsed = urlsplit(app_url.strip())
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise ValueError("A canonical HTTPS application origin is required.") from exc
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("A canonical HTTPS application origin is required.")
    return f"https://{parsed.netloc}"


def _unsubscribe_urls(
    app_origin: str,
    issued_token: IssuedUnsubscribeToken,
) -> tuple[str, str]:
    token_query = urlencode({"token": issued_token.token})
    return (
        f"{app_origin}/email/unsubscribe?{token_query}",
        f"{app_origin}/api/email-unsubscribe?{token_query}",
    )


def _idempotency_key(user_id: UUID, stream_type: str, logical_key: str) -> str:
    material = f"confcal:{user_id}:{stream_type}:{logical_key}".encode("utf-8")
    return f"confcal-{hashlib.sha256(material).hexdigest()}"


def _idempotency_window_expired(first_attempt_at: datetime | None, now: datetime) -> bool:
    if first_attempt_at is None:
        return True
    return (
        now - _stored_utc(first_attempt_at)
        >= RESEND_IDEMPOTENCY_RETRY_WINDOW
    )


def _stored_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _provider_message_id(response: requests.Response) -> str | None:
    try:
        result = response.json()
    except (ValueError, requests.RequestException):
        return None
    if not isinstance(result, dict):
        return None
    message_id = result.get("id")
    if (
        not isinstance(message_id, str)
        or not message_id.strip()
        or len(message_id) > 255
    ):
        return None
    return message_id.strip()


def _retry_at(
    now: datetime,
    attempt_count: int,
    retry_base: timedelta,
    retry_max: timedelta,
) -> datetime:
    exponent = max(0, attempt_count - 1)
    capped_delay_seconds = min(
        retry_base.total_seconds() * (2**exponent),
        retry_max.total_seconds(),
    )
    delay_seconds = random.uniform(capped_delay_seconds / 2, capped_delay_seconds)
    return now + timedelta(seconds=delay_seconds)
