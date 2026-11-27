ALTER TABLE public.email_digest_deliveries
    DROP COLUMN IF EXISTS retry_payload_encrypted,
    DROP COLUMN IF EXISTS first_attempt_at;
