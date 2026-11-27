BEGIN;

-- Keep signup provisioning active while rolling back profile synchronization.
DROP TRIGGER IF EXISTS auth_users_sync_public_user ON auth.users;
DROP FUNCTION IF EXISTS public.sync_auth_user_to_public_user();

COMMIT;
