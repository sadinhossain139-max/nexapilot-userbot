-- ============================================================================
-- NexaPilot Group-Only Escrow Rule — Idempotent SQL Migration
-- Auto-runs on startup via db_migrator.py. Safe to re-run; preserves all data.
-- ============================================================================

-- 1. Track the primary group card message_id on each escrow deal
ALTER TABLE public.escrow_deals
    ADD COLUMN IF NOT EXISTS group_message_id BIGINT;

-- 2. Owner-configurable flag per group: default FALSE = show masked wallet (last 3 digits only) in group
ALTER TABLE public.group_settings
    ADD COLUMN IF NOT EXISTS show_full_wallet_in_group BOOLEAN NOT NULL DEFAULT FALSE;
