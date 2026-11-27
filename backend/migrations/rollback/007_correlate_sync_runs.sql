BEGIN;

UPDATE public.sync_runs
SET status = 'failed'
WHERE status IN ('cancelled', 'skipped', 'lock_contended');

DROP INDEX IF EXISTS public.uq_sync_runs_github_run_attempt;

ALTER TABLE public.sync_runs
    DROP CONSTRAINT IF EXISTS ck_sync_runs_github_run_correlation,
    DROP CONSTRAINT IF EXISTS ck_sync_runs_status;

ALTER TABLE public.sync_runs
    DROP COLUMN IF EXISTS github_run_id,
    DROP COLUMN IF EXISTS github_run_attempt;

ALTER TABLE public.sync_runs
    ADD CONSTRAINT sync_runs_status_check
    CHECK (status IN ('running', 'success', 'failed'));

COMMIT;
