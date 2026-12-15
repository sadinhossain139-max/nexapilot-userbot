-- ============================================================================
-- NexaPilot AI-First Escrow — Idempotent SQL Migration
-- Auto-runs on startup via db_migrator.py. Safe to re-run; preserves all data.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.escrow_pending_proposals (
    id                 TEXT PRIMARY KEY,
    group_chat_id      BIGINT NOT NULL,
    buyer_id           BIGINT NOT NULL,
    buyer_username     TEXT,
    seller_id          BIGINT NOT NULL,
    seller_username    TEXT,
    item_description   TEXT NOT NULL,
    amount             NUMERIC(12,2) NOT NULL CHECK (amount > 0),
    fee_amount         NUMERIC(12,2) NOT NULL DEFAULT 0.00,
    fee_payer          TEXT NOT NULL DEFAULT 'seller',
    buyer_total_payable NUMERIC(12,2) NOT NULL DEFAULT 0.00,
    seller_payout      NUMERIC(12,2) NOT NULL DEFAULT 0.00,
    status             TEXT NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'confirmed', 'cancelled', 'expired')),
    created_deal_id    TEXT,
    confidence         NUMERIC(4,2) NOT NULL DEFAULT 0.90,
    reason             TEXT,
    expires_at         TIMESTAMPTZ NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_escrow_pending_proposals_group
    ON public.escrow_pending_proposals (group_chat_id, status, created_at DESC);
