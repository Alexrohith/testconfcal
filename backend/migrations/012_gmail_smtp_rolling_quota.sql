BEGIN;

CREATE TABLE public.email_gmail_quota_locks (
    id INTEGER PRIMARY KEY,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_email_gmail_quota_locks_singleton CHECK (id = 1)
);

INSERT INTO public.email_gmail_quota_locks (id) VALUES (1);

CREATE TABLE public.email_gmail_quota_reservations (
    id BIGSERIAL PRIMARY KEY,
    delivery_id BIGINT NOT NULL
        REFERENCES public.email_digest_deliveries(id)
        ON DELETE CASCADE,
    attempt_count INTEGER NOT NULL,
    priority VARCHAR(16) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'reserved',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_email_gmail_quota_reservations_attempt_count
        CHECK (attempt_count > 0),
    CONSTRAINT ck_email_gmail_quota_reservations_priority
        CHECK (priority IN ('digest', 'essential')),
    CONSTRAINT ck_email_gmail_quota_reservations_status
        CHECK (status IN ('reserved', 'consumed', 'released')),
    CONSTRAINT uq_email_gmail_quota_reservations_delivery_attempt
        UNIQUE (delivery_id, attempt_count)
);

CREATE INDEX ix_email_gmail_quota_reservations_status_created
    ON public.email_gmail_quota_reservations (status, created_at);

ALTER TABLE public.email_gmail_quota_locks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.email_gmail_quota_reservations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.email_gmail_quota_locks
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.email_gmail_quota_reservations
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.email_gmail_quota_reservations_id_seq
    FROM PUBLIC, anon, authenticated;

COMMIT;
