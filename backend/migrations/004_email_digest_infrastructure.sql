CREATE TABLE public.user_email_preferences (
    user_id UUID PRIMARY KEY
        REFERENCES public.users(id)
        ON DELETE CASCADE,
    daily_deadline_digest_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    weekly_new_conference_digest_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT INTO public.user_email_preferences (user_id)
SELECT id
FROM public.users
ON CONFLICT (user_id) DO NOTHING;

CREATE OR REPLACE FUNCTION public.seed_user_email_preferences()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
BEGIN
    INSERT INTO public.user_email_preferences (user_id)
    VALUES (NEW.id)
    ON CONFLICT (user_id) DO NOTHING;
    RETURN NEW;
END;
$function$;

CREATE TRIGGER users_seed_email_preferences
AFTER INSERT ON public.users
FOR EACH ROW
EXECUTE FUNCTION public.seed_user_email_preferences();

CREATE OR REPLACE FUNCTION public.set_user_email_preferences_updated_at()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $function$
BEGIN
    NEW.updated_at = CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$function$;

CREATE TRIGGER user_email_preferences_set_updated_at
BEFORE UPDATE ON public.user_email_preferences
FOR EACH ROW
EXECUTE FUNCTION public.set_user_email_preferences_updated_at();

CREATE TABLE public.email_digest_deliveries (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL
        REFERENCES public.users(id)
        ON DELETE CASCADE,
    stream_type VARCHAR(40) NOT NULL,
    logical_key VARCHAR(255) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    claim_token UUID,
    claimed_at TIMESTAMPTZ,
    claim_expires_at TIMESTAMPTZ,
    next_attempt_at TIMESTAMPTZ,
    sent_at TIMESTAMPTZ,
    provider_message_id VARCHAR(255),
    last_error_code VARCHAR(100),
    last_error_category VARCHAR(40),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_email_digest_deliveries_stream_type CHECK (
        stream_type IN ('daily_deadline', 'weekly_new_conference')
    ),
    CONSTRAINT ck_email_digest_deliveries_status CHECK (
        status IN ('pending', 'processing', 'sent', 'failed')
    ),
    CONSTRAINT ck_email_digest_deliveries_attempt_count CHECK (attempt_count >= 0),
    CONSTRAINT ck_email_digest_deliveries_error_category CHECK (
            last_error_category IS NULL
            OR last_error_category IN ('transient', 'rate_limited', 'permanent', 'unknown')
    ),
    CONSTRAINT ck_email_digest_deliveries_claim_state CHECK (
        (status = 'processing' AND claim_token IS NOT NULL AND claim_expires_at IS NOT NULL)
        OR
        (status <> 'processing' AND claim_token IS NULL AND claim_expires_at IS NULL)
    ),
    CONSTRAINT uq_email_digest_deliveries_logical_key
        UNIQUE (user_id, stream_type, logical_key)
);

CREATE INDEX ix_email_digest_deliveries_status_retry
    ON public.email_digest_deliveries (status, next_attempt_at, claim_expires_at);

ALTER TABLE public.user_email_preferences ENABLE ROW LEVEL SECURITY;

CREATE POLICY user_email_preferences_select_own
    ON public.user_email_preferences
    FOR SELECT
    TO authenticated
    USING (auth.uid() = user_id);

CREATE POLICY user_email_preferences_insert_own
    ON public.user_email_preferences
    FOR INSERT
    TO authenticated
    WITH CHECK (auth.uid() = user_id);

CREATE POLICY user_email_preferences_update_own
    ON public.user_email_preferences
    FOR UPDATE
    TO authenticated
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

REVOKE ALL ON TABLE public.user_email_preferences
    FROM PUBLIC, anon, authenticated;
GRANT SELECT ON TABLE public.user_email_preferences TO authenticated;
GRANT INSERT (user_id, daily_deadline_digest_enabled, weekly_new_conference_digest_enabled)
    ON TABLE public.user_email_preferences TO authenticated;
GRANT UPDATE (daily_deadline_digest_enabled, weekly_new_conference_digest_enabled)
    ON TABLE public.user_email_preferences TO authenticated;

ALTER TABLE public.email_digest_deliveries ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.email_digest_deliveries
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.email_digest_deliveries_id_seq
    FROM PUBLIC, anon, authenticated;
