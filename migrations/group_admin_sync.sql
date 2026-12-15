-- ============================================================================
-- NexaPilot Per-Group Telegram Admin Sync — Idempotent SQL Migration
-- Stores auto-discovered Telegram group owner (master), admins, and bot
-- permissions inside each group's isolated profile.
-- Auto-runs on startup via db_migrator.py. Safe to re-run; preserves all data.
-- ============================================================================

ALTER TABLE public.group_agent_profiles
    ADD COLUMN IF NOT EXISTS telegram_owner_id BIGINT;

ALTER TABLE public.group_agent_profiles
    ADD COLUMN IF NOT EXISTS telegram_admins JSONB NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE public.group_agent_profiles
    ADD COLUMN IF NOT EXISTS bot_permissions JSONB NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE public.group_agent_profiles
    ADD COLUMN IF NOT EXISTS admins_synced_at TIMESTAMPTZ;
