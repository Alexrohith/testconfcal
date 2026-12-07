BEGIN;

ALTER TABLE public.user_email_preferences
    ALTER COLUMN daily_deadline_digest_enabled SET DEFAULT TRUE,
    ALTER COLUMN weekly_new_conference_digest_enabled SET DEFAULT TRUE;

COMMIT;
