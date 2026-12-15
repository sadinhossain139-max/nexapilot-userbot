-- ============================================================================
-- NexaPilot Per-Group Smart Agent Brain — Idempotent SQL Migration
-- Auto-runs on startup via db_migrator.py. Safe to re-run; preserves all data.
-- Security: NEVER stores secrets, PINs, OTPs, or full wallet numbers.
-- ============================================================================

-- 1. Isolated Per-Group Agent Profile, Rules & Knowledge/FAQ
CREATE TABLE IF NOT EXISTS public.group_agent_profiles (
    group_chat_id     BIGINT PRIMARY KEY,
    group_title       TEXT,
    group_username    TEXT,
    purpose           TEXT NOT NULL DEFAULT 'buy_sell',
    language_pref     TEXT NOT NULL DEFAULT 'auto',
    tone              TEXT NOT NULL DEFAULT 'warm_smart',
    welcome_text      TEXT,
    rules_text        TEXT,
    structured_rules  JSONB NOT NULL DEFAULT '{}'::jsonb,
    knowledge_faq     JSONB NOT NULL DEFAULT '[]'::jsonb,
    rules_version     INTEGER NOT NULL DEFAULT 1,
    updated_by        BIGINT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. Versioned Rule-Change Audit Trail per Group
CREATE TABLE IF NOT EXISTS public.group_agent_rule_versions (
    id              BIGSERIAL PRIMARY KEY,
    group_chat_id   BIGINT NOT NULL,
    version         INTEGER NOT NULL,
    changed_by      BIGINT NOT NULL,
    changer_role    TEXT NOT NULL,
    change_summary  TEXT NOT NULL,
    rules_snapshot  JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_group_agent_rule_versions_group
    ON public.group_agent_rule_versions (group_chat_id, version DESC);
