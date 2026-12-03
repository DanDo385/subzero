-- 0028_dispatch_machine.sql
-- dispatch_jobs can name the machine that must claim them. Queued CLI jobs
-- from a chat app are for the Mac (cli_machine, default "mbp"); a runner on
-- another machine must not take one just because it shares the target.
-- Never edit this file after it has applied.
--
-- Reverse:
--   DROP INDEX IF EXISTS dispatch_jobs_machine_idx;
--   ALTER TABLE dispatch_jobs DROP COLUMN IF EXISTS machine;
--   DELETE FROM schema_migrations WHERE version = '0028_dispatch_machine';

ALTER TABLE dispatch_jobs ADD COLUMN IF NOT EXISTS machine TEXT;

CREATE INDEX IF NOT EXISTS dispatch_jobs_machine_idx
    ON dispatch_jobs (machine, status, created_at)
    WHERE status = 'queued';
