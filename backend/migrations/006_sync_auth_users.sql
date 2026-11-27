BEGIN;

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

DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'auth'
          AND c.relname = 'users'
          AND NOT t.tgisinternal
          AND t.tgname IN (
              'on_auth_user_created',
              'auth_users_provision_public_user'
          )
    ) THEN
        EXECUTE '
            CREATE TRIGGER auth_users_provision_public_user
            AFTER INSERT ON auth.users
            FOR EACH ROW
            EXECUTE FUNCTION public.provision_auth_user_to_public_user()
        ';
    END IF;
END;
$migration$;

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

DROP TRIGGER IF EXISTS auth_users_sync_public_user ON auth.users;
DROP TRIGGER IF EXISTS auth_users_delete_public_user ON auth.users;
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

COMMIT;
