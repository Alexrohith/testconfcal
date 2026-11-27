ALTER TABLE public.conferences
    ALTER COLUMN created_at
        SET DEFAULT timezone('UTC', CURRENT_TIMESTAMP),
    ALTER COLUMN updated_at
        SET DEFAULT timezone('UTC', CURRENT_TIMESTAMP);
