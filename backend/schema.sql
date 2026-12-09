CREATE TABLE conferences (
    id SERIAL PRIMARY KEY,

    source VARCHAR(50) NOT NULL,
    event_id INTEGER NOT NULL,

    title TEXT NOT NULL,

    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    paper_deadline DATE,

    city VARCHAR(255),
    region VARCHAR(255),
    country VARCHAR(255),
    venue TEXT,

    scope TEXT,
    about TEXT,

    format VARCHAR(50),
    is_virtual BOOLEAN DEFAULT FALSE,

    website TEXT,
    event_contact VARCHAR(255),

    ieee_region VARCHAR(255),

    ieee_detail_url TEXT,

    last_verified DATE,

    created_at TIMESTAMP WITHOUT TIME ZONE
        DEFAULT (timezone('UTC', CURRENT_TIMESTAMP)),
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
        DEFAULT (timezone('UTC', CURRENT_TIMESTAMP)),

    UNIQUE(source, event_id)
);


CREATE TABLE categories (
    id SERIAL PRIMARY KEY,

    name VARCHAR(100) UNIQUE NOT NULL,

    display_name VARCHAR(150) NOT NULL
);


CREATE TABLE conference_categories (
    conference_id INTEGER NOT NULL
        REFERENCES conferences(id)
        ON DELETE CASCADE,

    category_id INTEGER NOT NULL
        REFERENCES categories(id)
        ON DELETE CASCADE,

    PRIMARY KEY (conference_id, category_id)
);


CREATE TABLE users (
    id UUID PRIMARY KEY,

    email VARCHAR(255) UNIQUE NOT NULL,

    name VARCHAR(255),

    avatar_url TEXT,

    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE user_email_preferences (
    user_id UUID PRIMARY KEY
        REFERENCES users(id)
        ON DELETE CASCADE,
    daily_deadline_digest_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    weekly_new_conference_digest_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT INTO user_email_preferences (user_id)
SELECT id
FROM users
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

CREATE OR REPLACE FUNCTION public.provision_auth_user_to_public_user()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
DECLARE
    profile_name TEXT;
    profile_avatar_url TEXT;
BEGIN
    IF NEW.email IS NULL OR btrim(NEW.email) = '' THEN
        IF EXISTS (
            SELECT 1
            FROM public.users
            WHERE id = NEW.id
        ) THEN
            RAISE EXCEPTION 'A provisioned ConfCal user must retain an email address'
                USING ERRCODE = '23502';
        END IF;
        RETURN NEW;
    END IF;

    profile_name := COALESCE(
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'full_name'), ''),
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'name'), ''),
        NULLIF(
            btrim(
                concat_ws(
                    ' ',
                    NULLIF(btrim(NEW.raw_user_meta_data ->> 'given_name'), ''),
                    NULLIF(btrim(NEW.raw_user_meta_data ->> 'family_name'), '')
                )
            ),
            ''
        )
    );
    profile_name := left(profile_name, 255);

    profile_avatar_url := COALESCE(
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'avatar_url'), ''),
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'picture'), ''),
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'avatar'), '')
    );
    IF profile_avatar_url IS NOT NULL
        AND profile_avatar_url !~* '^https://[^[:space:]]+$' THEN
        profile_avatar_url := NULL;
    END IF;

    INSERT INTO public.users (id, email, name, avatar_url)
    VALUES (NEW.id, NEW.email, profile_name, profile_avatar_url)
    ON CONFLICT (id) DO UPDATE
    SET
        email = EXCLUDED.email,
        name = COALESCE(public.users.name, EXCLUDED.name),
        avatar_url = COALESCE(public.users.avatar_url, EXCLUDED.avatar_url);

    RETURN NEW;
END;
$function$;

CREATE TRIGGER auth_users_provision_public_user
AFTER INSERT ON auth.users
FOR EACH ROW
EXECUTE FUNCTION public.provision_auth_user_to_public_user();

REVOKE ALL ON FUNCTION public.provision_auth_user_to_public_user()
    FROM PUBLIC, anon, authenticated;

CREATE OR REPLACE FUNCTION public.sync_auth_user_to_public_user()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
DECLARE
    profile_name TEXT;
    profile_avatar_url TEXT;
    profile_changed BOOLEAN;
BEGIN
    IF NEW.email IS NULL OR btrim(NEW.email) = '' THEN
        IF EXISTS (
            SELECT 1
            FROM public.users
            WHERE id = NEW.id
        ) THEN
            RAISE EXCEPTION 'A provisioned ConfCal user must retain an email address'
                USING ERRCODE = '23502';
        END IF;
        RETURN NEW;
    END IF;

    profile_changed :=
        NEW.raw_user_meta_data IS DISTINCT FROM OLD.raw_user_meta_data;

    profile_name := COALESCE(
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'full_name'), ''),
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'name'), ''),
        NULLIF(
            btrim(
                concat_ws(
                    ' ',
                    NULLIF(btrim(NEW.raw_user_meta_data ->> 'given_name'), ''),
                    NULLIF(btrim(NEW.raw_user_meta_data ->> 'family_name'), '')
                )
            ),
            ''
        )
    );
    profile_name := left(profile_name, 255);

    profile_avatar_url := COALESCE(
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'avatar_url'), ''),
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'picture'), ''),
        NULLIF(btrim(NEW.raw_user_meta_data ->> 'avatar'), '')
    );
    IF profile_avatar_url IS NOT NULL
        AND profile_avatar_url !~* '^https://[^[:space:]]+$' THEN
        profile_avatar_url := NULL;
    END IF;

    INSERT INTO public.users (id, email, name, avatar_url)
    VALUES (NEW.id, NEW.email, profile_name, profile_avatar_url)
    ON CONFLICT (id) DO UPDATE
    SET
        email = EXCLUDED.email,
        name = CASE
            WHEN profile_changed
                THEN COALESCE(EXCLUDED.name, public.users.name)
            ELSE public.users.name
        END,
        avatar_url = CASE
            WHEN profile_changed
                THEN COALESCE(EXCLUDED.avatar_url, public.users.avatar_url)
            ELSE public.users.avatar_url
        END;

    RETURN NEW;
END;
$function$;

CREATE TRIGGER auth_users_sync_public_user
AFTER UPDATE OF email, raw_user_meta_data
ON auth.users
FOR EACH ROW
EXECUTE FUNCTION public.sync_auth_user_to_public_user();

REVOKE ALL ON FUNCTION public.sync_auth_user_to_public_user()
    FROM PUBLIC, anon, authenticated;

INSERT INTO public.users (id, email, name, avatar_url)
SELECT
    auth_user.id,
    auth_user.email,
    left(
        COALESCE(
            NULLIF(btrim(auth_user.raw_user_meta_data ->> 'full_name'), ''),
            NULLIF(btrim(auth_user.raw_user_meta_data ->> 'name'), ''),
            NULLIF(
                btrim(
                    concat_ws(
                        ' ',
                        NULLIF(btrim(auth_user.raw_user_meta_data ->> 'given_name'), ''),
                        NULLIF(btrim(auth_user.raw_user_meta_data ->> 'family_name'), '')
                    )
                ),
                ''
            )
        ),
        255
    ),
    CASE
        WHEN COALESCE(
            NULLIF(btrim(auth_user.raw_user_meta_data ->> 'avatar_url'), ''),
            NULLIF(btrim(auth_user.raw_user_meta_data ->> 'picture'), ''),
            NULLIF(btrim(auth_user.raw_user_meta_data ->> 'avatar'), '')
        ) ~* '^https://[^[:space:]]+$'
        THEN COALESCE(
            NULLIF(btrim(auth_user.raw_user_meta_data ->> 'avatar_url'), ''),
            NULLIF(btrim(auth_user.raw_user_meta_data ->> 'picture'), ''),
            NULLIF(btrim(auth_user.raw_user_meta_data ->> 'avatar'), '')
        )
        ELSE NULL
    END
FROM auth.users AS auth_user
WHERE auth_user.email IS NOT NULL
  AND btrim(auth_user.email) <> ''
ON CONFLICT (id) DO UPDATE
SET
    email = EXCLUDED.email,
    name = COALESCE(public.users.name, EXCLUDED.name),
    avatar_url = COALESCE(public.users.avatar_url, EXCLUDED.avatar_url);

CREATE TABLE user_interests (
    user_id UUID NOT NULL
        REFERENCES users(id)
        ON DELETE CASCADE,

    category_id INTEGER NOT NULL
        REFERENCES categories(id)
        ON DELETE CASCADE,

    PRIMARY KEY (user_id, category_id)
);


CREATE TABLE saved_conferences (
    user_id UUID NOT NULL
        REFERENCES users(id)
        ON DELETE CASCADE,

    conference_id INTEGER NOT NULL
        REFERENCES conferences(id)
        ON DELETE CASCADE,

    saved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

    PRIMARY KEY (user_id, conference_id)
);


CREATE TABLE deadline_reminders (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL
        REFERENCES users(id)
        ON DELETE CASCADE,
    conference_id INTEGER NOT NULL
        REFERENCES conferences(id)
        ON DELETE CASCADE,
    days_before INTEGER NOT NULL
        CHECK (days_before IN (1, 3, 7)),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (user_id, conference_id)
);

CREATE INDEX ix_deadline_reminders_user_enabled
    ON deadline_reminders (user_id, enabled);

CREATE INDEX ix_deadline_reminders_enabled_conference
    ON deadline_reminders (enabled, conference_id);


CREATE TABLE user_notifications (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL
        REFERENCES users(id)
        ON DELETE CASCADE,
    reminder_id BIGINT NOT NULL
        REFERENCES deadline_reminders(id)
        ON DELETE CASCADE,
    conference_id INTEGER NOT NULL
        REFERENCES conferences(id)
        ON DELETE CASCADE,
    paper_deadline DATE NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    read_at TIMESTAMP NULL,
    UNIQUE (reminder_id, paper_deadline)
);

CREATE INDEX ix_user_notifications_user_created
    ON user_notifications (user_id, created_at DESC);

CREATE INDEX ix_user_notifications_user_unread
    ON user_notifications (user_id, created_at DESC)
    WHERE read_at IS NULL;

CREATE TABLE email_digest_deliveries (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL
        REFERENCES users(id)
        ON DELETE CASCADE,
    stream_type VARCHAR(40) NOT NULL,
    logical_key VARCHAR(255) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    claim_token UUID,
    claimed_at TIMESTAMPTZ,
    claim_expires_at TIMESTAMPTZ,
    first_attempt_at TIMESTAMPTZ,
    next_attempt_at TIMESTAMPTZ,
    sent_at TIMESTAMPTZ,
    retry_payload_encrypted TEXT,
    provider_message_id VARCHAR(255),
    last_error_code VARCHAR(100),
    last_error_category VARCHAR(40),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_email_digest_deliveries_stream_type CHECK (
        stream_type IN ('daily_deadline', 'weekly_new_conference', 'transactional')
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
    ON email_digest_deliveries (status, next_attempt_at, claim_expires_at);

CREATE TABLE email_resend_quota_usage (
    period_type VARCHAR(8) NOT NULL
        CHECK (period_type IN ('day', 'month')),
    period_start DATE NOT NULL,
    used_count INTEGER NOT NULL DEFAULT 0,
    digest_count INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (period_type, period_start),
    CHECK (
        used_count >= 0
        AND digest_count >= 0
        AND digest_count <= used_count
    )
);

CREATE TABLE email_resend_quota_reservations (
    id BIGSERIAL PRIMARY KEY,
    delivery_id BIGINT NOT NULL
        REFERENCES email_digest_deliveries(id)
        ON DELETE CASCADE,
    attempt_count INTEGER NOT NULL CHECK (attempt_count > 0),
    period_day DATE NOT NULL,
    period_month DATE NOT NULL,
    priority VARCHAR(16) NOT NULL
        CHECK (priority IN ('digest', 'essential')),
    status VARCHAR(16) NOT NULL DEFAULT 'reserved'
        CHECK (status IN ('reserved', 'consumed', 'released')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (delivery_id, attempt_count)
);

CREATE INDEX ix_email_resend_quota_reservations_day_status
    ON email_resend_quota_reservations (period_day, status);

CREATE TABLE email_gmail_quota_locks (
    id INTEGER PRIMARY KEY,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_email_gmail_quota_locks_singleton CHECK (id = 1)
);

INSERT INTO email_gmail_quota_locks (id) VALUES (1);

CREATE TABLE email_gmail_quota_reservations (
    id BIGSERIAL PRIMARY KEY,
    delivery_id BIGINT NOT NULL
        REFERENCES email_digest_deliveries(id)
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
    ON email_gmail_quota_reservations (status, created_at);

CREATE TABLE email_unsubscribe_tokens (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL
        REFERENCES users(id)
        ON DELETE CASCADE,
    stream_type VARCHAR(40) NOT NULL
        CHECK (stream_type IN ('daily_deadline_digest', 'weekly_new_conference_digest')),
    token_hash VARCHAR(64) NOT NULL
        CHECK (length(token_hash) = 64),
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (token_hash)
);

CREATE INDEX ix_email_unsubscribe_tokens_user_stream
    ON email_unsubscribe_tokens (user_id, stream_type, revoked_at);

ALTER TABLE deadline_reminders ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_notifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_email_preferences ENABLE ROW LEVEL SECURITY;
ALTER TABLE email_digest_deliveries ENABLE ROW LEVEL SECURITY;
ALTER TABLE email_resend_quota_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE email_resend_quota_reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE email_gmail_quota_locks ENABLE ROW LEVEL SECURITY;
ALTER TABLE email_gmail_quota_reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE email_unsubscribe_tokens ENABLE ROW LEVEL SECURITY;

CREATE POLICY deadline_reminders_select_own
    ON deadline_reminders
    FOR SELECT
    TO authenticated
    USING (auth.uid() = user_id);

CREATE POLICY deadline_reminders_insert_own
    ON deadline_reminders
    FOR INSERT
    TO authenticated
    WITH CHECK (auth.uid() = user_id);

CREATE POLICY deadline_reminders_update_own
    ON deadline_reminders
    FOR UPDATE
    TO authenticated
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

CREATE POLICY deadline_reminders_delete_own
    ON deadline_reminders
    FOR DELETE
    TO authenticated
    USING (auth.uid() = user_id);

CREATE POLICY user_notifications_select_own
    ON user_notifications
    FOR SELECT
    TO authenticated
    USING (auth.uid() = user_id);

CREATE POLICY user_notifications_update_own
    ON user_notifications
    FOR UPDATE
    TO authenticated
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

CREATE POLICY user_email_preferences_select_own
    ON user_email_preferences
    FOR SELECT
    TO authenticated
    USING (auth.uid() = user_id);

CREATE POLICY user_email_preferences_insert_own
    ON user_email_preferences
    FOR INSERT
    TO authenticated
    WITH CHECK (auth.uid() = user_id);

CREATE POLICY user_email_preferences_update_own
    ON user_email_preferences
    FOR UPDATE
    TO authenticated
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

REVOKE ALL ON TABLE deadline_reminders, user_notifications
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE user_email_preferences, email_digest_deliveries
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE email_resend_quota_usage, email_resend_quota_reservations
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE email_gmail_quota_locks, email_gmail_quota_reservations
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE email_unsubscribe_tokens
    FROM PUBLIC, anon, authenticated;
GRANT SELECT, DELETE ON TABLE deadline_reminders TO authenticated;
GRANT INSERT (user_id, conference_id, days_before, enabled)
    ON TABLE deadline_reminders TO authenticated;
GRANT UPDATE (conference_id, days_before, enabled)
    ON TABLE deadline_reminders TO authenticated;
GRANT SELECT ON TABLE user_notifications TO authenticated;
GRANT UPDATE (read_at) ON TABLE user_notifications TO authenticated;
GRANT SELECT ON TABLE user_email_preferences TO authenticated;
GRANT INSERT (user_id, daily_deadline_digest_enabled, weekly_new_conference_digest_enabled)
    ON TABLE user_email_preferences TO authenticated;
GRANT UPDATE (daily_deadline_digest_enabled, weekly_new_conference_digest_enabled)
    ON TABLE user_email_preferences TO authenticated;

REVOKE ALL ON SEQUENCE deadline_reminders_id_seq FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE user_notifications_id_seq FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE email_digest_deliveries_id_seq FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE email_resend_quota_reservations_id_seq
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE email_gmail_quota_reservations_id_seq
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE email_unsubscribe_tokens_id_seq FROM PUBLIC, anon, authenticated;
GRANT USAGE, SELECT ON SEQUENCE deadline_reminders_id_seq TO authenticated;

CREATE TABLE sync_runs (
    id BIGSERIAL PRIMARY KEY,

    source VARCHAR(50) NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMPTZ,
    github_run_id BIGINT,
    github_run_attempt INTEGER,
    status VARCHAR(20) NOT NULL DEFAULT 'running'
        CONSTRAINT ck_sync_runs_status
        CHECK (
            status IN (
                'running',
                'success',
                'failed',
                'cancelled',
                'skipped',
                'lock_contended'
            )
        ),

    CONSTRAINT ck_sync_runs_github_run_correlation CHECK (
        (github_run_id IS NULL AND github_run_attempt IS NULL)
        OR (
            github_run_id IS NOT NULL
            AND github_run_attempt IS NOT NULL
            AND github_run_id > 0
            AND github_run_attempt > 0
        )
    ),

    categories_searched INTEGER NOT NULL DEFAULT 0,
    raw_records INTEGER NOT NULL DEFAULT 0,
    unique_event_ids INTEGER NOT NULL DEFAULT 0,
    details_fetched INTEGER NOT NULL DEFAULT 0,
    failed_details INTEGER NOT NULL DEFAULT 0,
    inserted INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    unchanged INTEGER NOT NULL DEFAULT 0,
    category_links_added INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);

CREATE INDEX ix_sync_runs_source_started_at
    ON sync_runs (source, started_at DESC);

CREATE UNIQUE INDEX uq_sync_runs_github_run_attempt
    ON sync_runs (github_run_id, github_run_attempt)
    WHERE github_run_id IS NOT NULL;
