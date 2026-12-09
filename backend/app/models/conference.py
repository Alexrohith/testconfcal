from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Date,
    ForeignKey,
    Integer,
    String,
    Text,
    BigInteger,
    CheckConstraint,
    UniqueConstraint,
    Index,
    Uuid,
    text,
)

from app.database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(Uuid(as_uuid=True), primary_key=True)
    email = Column(String(255), nullable=False, unique=True)
    name = Column(String(255))
    avatar_url = Column(Text)
    created_at = Column(
        DateTime(timezone=False),
        server_default=text("CURRENT_TIMESTAMP"),
    )


class Conference(Base):
    __tablename__ = "conferences"
    __table_args__ = (
        UniqueConstraint("source", "event_id", name="uq_conferences_source_event_id"),
    )

    id = Column(Integer, primary_key=True)

    source = Column(String(50), nullable=False)
    event_id = Column(Integer, nullable=False)

    title = Column(Text, nullable=False)

    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    paper_deadline = Column(Date)

    city = Column(String(255))
    region = Column(String(255))
    country = Column(String(255))
    venue = Column(Text)

    scope = Column(Text)
    about = Column(Text)

    format = Column(String(50))
    is_virtual = Column(Boolean, default=False)

    website = Column(Text)
    event_contact = Column(String(255))

    ieee_region = Column(String(255))
    ieee_detail_url = Column(Text)

    last_verified = Column(Date)
    created_at = Column(
        DateTime(timezone=False),
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at = Column(
        DateTime(timezone=False),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class UserEmailPreference(Base):
    __tablename__ = "user_email_preferences"

    user_id = Column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    daily_deadline_digest_enabled = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("TRUE"),
    )
    weekly_new_conference_digest_enabled = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("TRUE"),
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class EmailDigestDelivery(Base):
    __tablename__ = "email_digest_deliveries"
    __table_args__ = (
        CheckConstraint(
            "stream_type IN ('daily_deadline', 'weekly_new_conference', 'transactional')",
            name="ck_email_digest_deliveries_stream_type",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'sent', 'failed')",
            name="ck_email_digest_deliveries_status",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_email_digest_deliveries_attempt_count",
        ),
        CheckConstraint(
            "last_error_category IS NULL OR last_error_category IN "
            "('transient', 'rate_limited', 'permanent', 'unknown')",
            name="ck_email_digest_deliveries_error_category",
        ),
        CheckConstraint(
            "(status = 'processing' AND claim_token IS NOT NULL "
            "AND claim_expires_at IS NOT NULL) OR "
            "(status <> 'processing' AND claim_token IS NULL "
            "AND claim_expires_at IS NULL)",
            name="ck_email_digest_deliveries_claim_state",
        ),
        UniqueConstraint(
            "user_id",
            "stream_type",
            "logical_key",
            name="uq_email_digest_deliveries_logical_key",
        ),
        Index(
            "ix_email_digest_deliveries_status_retry",
            "status",
            "next_attempt_at",
            "claim_expires_at",
        ),
    )

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    user_id = Column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    stream_type = Column(String(40), nullable=False)
    logical_key = Column(String(255), nullable=False)
    status = Column(String(16), nullable=False, default="pending", server_default=text("'pending'"))
    attempt_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    claim_token = Column(Uuid(as_uuid=True))
    claimed_at = Column(DateTime(timezone=True))
    claim_expires_at = Column(DateTime(timezone=True))
    first_attempt_at = Column(DateTime(timezone=True))
    next_attempt_at = Column(DateTime(timezone=True))
    sent_at = Column(DateTime(timezone=True))
    retry_payload_encrypted = Column(Text)
    provider_message_id = Column(String(255))
    last_error_code = Column(String(100))
    last_error_category = Column(String(40))
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class EmailResendQuotaUsage(Base):
    __tablename__ = "email_resend_quota_usage"
    __table_args__ = (
        CheckConstraint(
            "period_type IN ('day', 'month')",
            name="ck_email_resend_quota_usage_period_type",
        ),
        CheckConstraint(
            "used_count >= 0 AND digest_count >= 0 AND digest_count <= used_count",
            name="ck_email_resend_quota_usage_counts",
        ),
    )

    period_type = Column(String(8), primary_key=True)
    period_start = Column(Date, primary_key=True)
    used_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    digest_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class EmailResendQuotaReservation(Base):
    __tablename__ = "email_resend_quota_reservations"
    __table_args__ = (
        CheckConstraint(
            "attempt_count > 0",
            name="ck_email_resend_quota_reservations_attempt_count",
        ),
        CheckConstraint(
            "priority IN ('digest', 'essential')",
            name="ck_email_resend_quota_reservations_priority",
        ),
        CheckConstraint(
            "status IN ('reserved', 'consumed', 'released')",
            name="ck_email_resend_quota_reservations_status",
        ),
        UniqueConstraint(
            "delivery_id",
            "attempt_count",
            name="uq_email_resend_quota_reservations_delivery_attempt",
        ),
        Index(
            "ix_email_resend_quota_reservations_day_status",
            "period_day",
            "status",
        ),
    )

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    delivery_id = Column(
        BigInteger,
        ForeignKey("email_digest_deliveries.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempt_count = Column(Integer, nullable=False)
    period_day = Column(Date, nullable=False)
    period_month = Column(Date, nullable=False)
    priority = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False, default="reserved", server_default=text("'reserved'"))
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class EmailGmailQuotaLock(Base):
    __tablename__ = "email_gmail_quota_locks"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_email_gmail_quota_locks_singleton"),
    )

    id = Column(Integer, primary_key=True)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class EmailGmailQuotaReservation(Base):
    __tablename__ = "email_gmail_quota_reservations"
    __table_args__ = (
        CheckConstraint(
            "attempt_count > 0",
            name="ck_email_gmail_quota_reservations_attempt_count",
        ),
        CheckConstraint(
            "priority IN ('digest', 'essential')",
            name="ck_email_gmail_quota_reservations_priority",
        ),
        CheckConstraint(
            "status IN ('reserved', 'consumed', 'released')",
            name="ck_email_gmail_quota_reservations_status",
        ),
        UniqueConstraint(
            "delivery_id",
            "attempt_count",
            name="uq_email_gmail_quota_reservations_delivery_attempt",
        ),
        Index(
            "ix_email_gmail_quota_reservations_status_created",
            "status",
            "created_at",
        ),
    )

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    delivery_id = Column(
        BigInteger,
        ForeignKey("email_digest_deliveries.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempt_count = Column(Integer, nullable=False)
    priority = Column(String(16), nullable=False)
    status = Column(
        String(16),
        nullable=False,
        default="reserved",
        server_default=text("'reserved'"),
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class EmailUnsubscribeToken(Base):
    __tablename__ = "email_unsubscribe_tokens"
    __table_args__ = (
        CheckConstraint(
            "stream_type IN ('daily_deadline_digest', 'weekly_new_conference_digest')",
            name="ck_email_unsubscribe_tokens_stream_type",
        ),
        CheckConstraint(
            "length(token_hash) = 64",
            name="ck_email_unsubscribe_tokens_hash_length",
        ),
        UniqueConstraint("token_hash", name="uq_email_unsubscribe_tokens_hash"),
        Index(
            "ix_email_unsubscribe_tokens_user_stream",
            "user_id",
            "stream_type",
            "revoked_at",
        ),
    )

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    user_id = Column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    stream_type = Column(String(40), nullable=False)
    token_hash = Column(String(64), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True))
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class DeadlineReminder(Base):
    __tablename__ = "deadline_reminders"
    __table_args__ = (
        CheckConstraint("days_before IN (1, 3, 7)", name="ck_deadline_reminders_days_before"),
        UniqueConstraint("user_id", "conference_id", name="uq_deadline_reminders_user_conference"),
        Index("ix_deadline_reminders_user_enabled", "user_id", "enabled"),
        Index("ix_deadline_reminders_enabled_conference", "enabled", "conference_id"),
    )

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    user_id = Column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    conference_id = Column(Integer, ForeignKey("conferences.id", ondelete="CASCADE"), nullable=False)
    days_before = Column(Integer, nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    updated_at = Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP"))


class UserNotification(Base):
    __tablename__ = "user_notifications"
    __table_args__ = (
        UniqueConstraint("reminder_id", "paper_deadline", name="uq_user_notifications_reminder_deadline"),
        Index(
            "ix_user_notifications_user_created",
            "user_id",
            text("created_at DESC"),
        ),
        Index(
            "ix_user_notifications_user_unread",
            "user_id",
            text("created_at DESC"),
            postgresql_where=text("read_at IS NULL"),
        ),
    )

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    user_id = Column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    reminder_id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("deadline_reminders.id", ondelete="CASCADE"),
        nullable=False,
    )
    conference_id = Column(Integer, ForeignKey("conferences.id", ondelete="CASCADE"), nullable=False)
    paper_deadline = Column(Date, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    read_at = Column(DateTime)

