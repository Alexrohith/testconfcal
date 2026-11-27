CREATE TABLE public.email_unsubscribe_tokens (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL
        REFERENCES public.users(id)
        ON DELETE CASCADE,
    stream_type VARCHAR(40) NOT NULL,
    token_hash VARCHAR(64) NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_email_unsubscribe_tokens_stream_type CHECK (
        stream_type IN ('daily_deadline_digest', 'weekly_new_conference_digest')
    ),
    CONSTRAINT ck_email_unsubscribe_tokens_hash_length CHECK (
        length(token_hash) = 64
    ),
    CONSTRAINT uq_email_unsubscribe_tokens_hash UNIQUE (token_hash)
);

CREATE INDEX ix_email_unsubscribe_tokens_user_stream
    ON public.email_unsubscribe_tokens (user_id, stream_type, revoked_at);

ALTER TABLE public.email_unsubscribe_tokens ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.email_unsubscribe_tokens
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.email_unsubscribe_tokens_id_seq
    FROM PUBLIC, anon, authenticated;
