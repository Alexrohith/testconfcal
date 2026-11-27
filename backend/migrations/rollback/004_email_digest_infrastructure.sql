DROP TRIGGER IF EXISTS user_email_preferences_set_updated_at
    ON public.user_email_preferences;
DROP TRIGGER IF EXISTS users_seed_email_preferences
    ON public.users;

DROP FUNCTION IF EXISTS public.set_user_email_preferences_updated_at();
DROP FUNCTION IF EXISTS public.seed_user_email_preferences();

DROP TABLE IF EXISTS public.email_digest_deliveries;
DROP TABLE IF EXISTS public.user_email_preferences;
