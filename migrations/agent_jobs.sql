-- ============================================================================
-- NexaPilot Universal Agent Scheduled Jobs (`agent_jobs`)
-- Idempotent Supabase SQL Migration — Safe to re-run without data loss.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.agent_jobs (
    id              TEXT PRIMARY KEY,                          -- e.g. JOB-A1B2C3
    owner_user_id   BIGINT NOT NULL,
    title           TEXT NOT NULL,                             -- Human-friendly label
    execution_mode  TEXT NOT NULL DEFAULT 'direct_tool',       -- 'direct_tool' | 'ai_task'
    tool_name       TEXT,                                      -- Used when execution_mode = 'direct_tool'
    tool_args       JSONB NOT NULL DEFAULT '{}'::jsonb,        -- Single target OR targets/to_chats array
    ai_instruction  TEXT,                                      -- Used when execution_mode = 'ai_task'
    schedule_type   TEXT NOT NULL DEFAULT 'interval',          -- 'interval' | 'once' | 'daily'
    interval_minutes INT,                                      -- e.g. 10 for every 10 minutes
    daily_time      TEXT,                                      -- e.g. '09:30' in timezone
    timezone        TEXT NOT NULL DEFAULT 'Asia/Dhaka',
    run_at          TIMESTAMPTZ,                               -- For 'once' jobs
    next_run_at     TIMESTAMPTZ,
    last_run_at     TIMESTAMPTZ,
    last_status     TEXT,                                      -- 'ok' | 'error' | 'skipped_floodwait' | 'paused_expired' | 'permission_denied'
    last_error      TEXT,
    run_count       INT NOT NULL DEFAULT 0,
    max_runs        INT,                                       -- NULL = run until paused/deleted/expired
    notify_owner    BOOLEAN NOT NULL DEFAULT FALSE,
    status          TEXT NOT NULL DEFAULT 'active',            -- 'active' | 'paused' | 'completed' | 'stopped'
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_agent_jobs_owner_status
    ON public.agent_jobs (owner_user_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_agent_jobs_active_next
    ON public.agent_jobs (status, next_run_at);
