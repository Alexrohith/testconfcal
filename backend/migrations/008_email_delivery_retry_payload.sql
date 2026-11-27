ALTER TABLE public.email_digest_deliveries
    ADD COLUMN first_attempt_at TIMESTAMPTZ,
    ADD COLUMN retry_payload_encrypted TEXT;
