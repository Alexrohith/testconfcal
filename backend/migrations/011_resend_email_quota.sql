BEGIN;

ALTER TABLE public.email_digest_deliveries
    DROP CONSTRAINT ck_email_digest_deliveries_stream_type,
    ADD CONSTRAINT ck_email_digest_deliveries_stream_type
        CHECK (
            stream_type IN (
                'daily_deadline',
                'weekly_new_conference',
                'transactional'
            )
        );

CREATE TABLE public.email_resend_quota_usage (
    period_type VARCHAR(8) NOT NULL,
    period_start DATE NOT NULL,
    used_count INTEGER NOT NULL DEFAULT 0,
    digest_count INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (period_type, period_start),
    CONSTRAINT ck_email_resend_quota_usage_period_type
        CHECK (period_type IN ('day', 'month')),
    CONSTRAINT ck_email_resend_quota_usage_counts
        CHECK (
            used_count >= 0
            AND digest_count >= 0
            AND digest_count <= used_count
        )
);

CREATE TABLE public.email_resend_quota_reservations (
    id BIGSERIAL PRIMARY KEY,
    delivery_id BIGINT NOT NULL
        REFERENCES public.email_digest_deliveries(id)
        ON DELETE CASCADE,
    attempt_count INTEGER NOT NULL,
    period_day DATE NOT NULL,
    period_month DATE NOT NULL,
    priority VARCHAR(16) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'reserved',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_email_resend_quota_reservations_attempt_count
        CHECK (attempt_count > 0),
    CONSTRAINT ck_email_resend_quota_reservations_priority
        CHECK (priority IN ('digest', 'essential')),
    CONSTRAINT ck_email_resend_quota_reservations_status
        CHECK (status IN ('reserved', 'consumed', 'released')),
    CONSTRAINT uq_email_resend_quota_reservations_delivery_attempt
        UNIQUE (delivery_id, attempt_count)
);

CREATE INDEX ix_email_resend_quota_reservations_day_status
    ON public.email_resend_quota_reservations (period_day, status);

ALTER TABLE public.email_resend_quota_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.email_resend_quota_reservations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.email_resend_quota_usage
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.email_resend_quota_reservations
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.email_resend_quota_reservations_id_seq
    FROM PUBLIC, anon, authenticated;

COMMIT;
