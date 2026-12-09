BEGIN;

ALTER TABLE public.email_digest_deliveries
    DROP CONSTRAINT ck_email_digest_deliveries_stream_type,
    ADD CONSTRAINT ck_email_digest_deliveries_stream_type
        CHECK (stream_type IN ('daily_deadline', 'weekly_new_conference'));

DROP TABLE IF EXISTS public.email_resend_quota_reservations;
DROP TABLE IF EXISTS public.email_resend_quota_usage;

COMMIT;
