BEGIN;

ALTER TABLE public.sync_runs
    ADD COLUMN IF NOT EXISTS github_run_id BIGINT,
    ADD COLUMN IF NOT EXISTS github_run_attempt INTEGER;

ALTER TABLE public.sync_runs
    DROP CONSTRAINT IF EXISTS sync_runs_status_check,
    DROP CONSTRAINT IF EXISTS ck_sync_runs_status;

ALTER TABLE public.sync_runs
    ADD CONSTRAINT ck_sync_runs_status
    CHECK (
        status IN (
            'running',
            'success',
            'failed',
            'cancelled',
            'skipped',
            'lock_contended'
        )
    );

ALTER TABLE public.sync_runs
    DROP CONSTRAINT IF EXISTS ck_sync_runs_github_run_correlation;

ALTER TABLE public.sync_runs
    ADD CONSTRAINT ck_sync_runs_github_run_correlation CHECK (
        (github_run_id IS NULL AND github_run_attempt IS NULL)
        OR (
            github_run_id IS NOT NULL
            AND github_run_attempt IS NOT NULL
            AND github_run_id > 0
            AND github_run_attempt > 0
        )
    );

CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_runs_github_run_attempt
    ON public.sync_runs (github_run_id, github_run_attempt)
    WHERE github_run_id IS NOT NULL;

COMMIT;
