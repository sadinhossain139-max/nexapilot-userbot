-- ============================================================================
-- NexaPilot Phase 1: Escrow + Group Management — Idempotent SQL Migration
-- Run once in Supabase SQL Editor. Safe to re-run; preserves all existing data.
-- Security: NEVER stores wallet passwords or PINs.
-- ============================================================================

-- 1. Escrow Admin Registry
CREATE TABLE IF NOT EXISTS public.escrow_admins (
    telegram_user_id       BIGINT PRIMARY KEY,
    username               TEXT,
    display_name           TEXT,
    bkash_number           TEXT,
    nagad_number           TEXT,
    status                 TEXT NOT NULL DEFAULT 'offline'
                           CHECK (status IN ('online', 'offline', 'busy')),
    max_active_deals       INTEGER NOT NULL DEFAULT 5 CHECK (max_active_deals >= 1),
    max_deal_amount        NUMERIC(12,2) NOT NULL DEFAULT 100000.00 CHECK (max_deal_amount > 0),
    fee_share_percent      NUMERIC(5,2) NOT NULL DEFAULT 50.00
                           CHECK (fee_share_percent >= 0 AND fee_share_percent <= 100),
    is_active              BOOLEAN NOT NULL DEFAULT TRUE,
    rr_last_assigned_at    TIMESTAMPTZ,
    pending_wallet_change  JSONB,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_escrow_admins_status
    ON public.escrow_admins (is_active, status, rr_last_assigned_at ASC NULLS FIRST);

-- 2. Escrow Deals (Strict State Machine)
CREATE TABLE IF NOT EXISTS public.escrow_deals (
    id                      TEXT PRIMARY KEY,
    group_chat_id           BIGINT,
    buyer_id                BIGINT NOT NULL,
    buyer_username          TEXT,
    seller_id               BIGINT NOT NULL,
    seller_username         TEXT,
    item_description        TEXT NOT NULL,
    amount                  NUMERIC(12,2) NOT NULL CHECK (amount > 0),
    fee_amount              NUMERIC(12,2) NOT NULL DEFAULT 0.00 CHECK (fee_amount >= 0),
    seller_payout           NUMERIC(12,2) NOT NULL DEFAULT 0.00 CHECK (seller_payout >= 0),
    admin_fee_share         NUMERIC(12,2) NOT NULL DEFAULT 0.00 CHECK (admin_fee_share >= 0),
    owner_fee_share         NUMERIC(12,2) NOT NULL DEFAULT 0.00 CHECK (owner_fee_share >= 0),
    assigned_admin_id       BIGINT REFERENCES public.escrow_admins(telegram_user_id),
    selection_mode          TEXT NOT NULL DEFAULT 'round_robin'
                            CHECK (selection_mode IN ('manual', 'round_robin')),
    declined_admin_ids      JSONB NOT NULL DEFAULT '[]'::jsonb,
    admin_offer_expires_at  TIMESTAMPTZ,
    status                  TEXT NOT NULL DEFAULT 'created'
                            CHECK (status IN (
                                'created',
                                'admin_assigned',
                                'awaiting_payment',
                                'payment_submitted',
                                'admin_approved',
                                'delivered',
                                'buyer_confirmed',
                                'released',
                                'completed',
                                'disputed',
                                'refunded',
                                'cancelled',
                                'expired'
                            )),
    payment_method          TEXT CHECK (payment_method IS NULL OR payment_method IN ('bkash', 'nagad')),
    payment_wallet_shown    TEXT,
    payment_trx_id          TEXT UNIQUE,
    payment_submitted_at    TIMESTAMPTZ,
    admin_approved_at       TIMESTAMPTZ,
    delivered_at            TIMESTAMPTZ,
    buyer_confirmed_at      TIMESTAMPTZ,
    release_trx_id          TEXT UNIQUE,
    released_at             TIMESTAMPTZ,
    completed_at            TIMESTAMPTZ,
    dispute_reason          TEXT,
    scammer_flagged         BOOLEAN NOT NULL DEFAULT FALSE,
    scammer_flag_details    JSONB,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_escrow_deals_status
    ON public.escrow_deals (status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_escrow_deals_admin
    ON public.escrow_deals (assigned_admin_id, status);
CREATE INDEX IF NOT EXISTS idx_escrow_deals_buyer
    ON public.escrow_deals (buyer_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_escrow_deals_seller
    ON public.escrow_deals (seller_id, created_at DESC);

-- 3. Global Normalized TrxID Anti-Replay Table
CREATE TABLE IF NOT EXISTS public.escrow_used_trx_ids (
    trx_id_norm    TEXT PRIMARY KEY,
    deal_id        TEXT NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'buyer_payment'
                   CHECK (kind IN ('buyer_payment', 'admin_release')),
    submitted_by   BIGINT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 4. Group Moderation: Escalating Warnings & Appeals
CREATE TABLE IF NOT EXISTS public.group_warnings (
    id                  BIGSERIAL PRIMARY KEY,
    group_chat_id       BIGINT NOT NULL,
    target_user_id      BIGINT NOT NULL,
    target_username     TEXT,
    reason              TEXT NOT NULL,
    issued_by           BIGINT NOT NULL,
    warning_number      INTEGER NOT NULL DEFAULT 1,
    punishment_applied  TEXT NOT NULL DEFAULT 'warn'
                        CHECK (punishment_applied IN ('warn', 'mute_1h', 'mute_24h', 'mute_7d_ban_proposed')),
    expires_at          TIMESTAMPTZ,
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    appeal_status       TEXT NOT NULL DEFAULT 'none'
                        CHECK (appeal_status IN ('none', 'pending', 'approved', 'rejected')),
    appeal_text         TEXT,
    appeal_resolved_by  BIGINT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_group_warnings_user
    ON public.group_warnings (group_chat_id, target_user_id, is_active);

-- 5. Group Moderation: Timed Mutes (Auto-Unmute)
CREATE TABLE IF NOT EXISTS public.group_mutes (
    id              BIGSERIAL PRIMARY KEY,
    group_chat_id   BIGINT NOT NULL,
    target_user_id  BIGINT NOT NULL,
    reason          TEXT NOT NULL,
    muted_by        BIGINT NOT NULL,
    unmute_at       TIMESTAMPTZ NOT NULL,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    unmuted_at      TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_group_mutes_active
    ON public.group_mutes (is_active, unmute_at ASC);

-- 6. Group Moderation: Bans (Separate from Mute; Owner-Only Unban)
CREATE TABLE IF NOT EXISTS public.group_bans (
    id               BIGSERIAL PRIMARY KEY,
    group_chat_id    BIGINT NOT NULL,
    target_user_id   BIGINT NOT NULL,
    target_username  TEXT,
    reason           TEXT NOT NULL,
    evidence         TEXT,
    banned_by        BIGINT NOT NULL,
    is_active        BOOLEAN NOT NULL DEFAULT TRUE,
    unbanned_by      BIGINT,
    unbanned_at      TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_group_bans_user
    ON public.group_bans (group_chat_id, target_user_id, is_active);

-- 7. Scammer Registry (ID, Username History, Wallet Numbers, Pattern, Evidence)
CREATE TABLE IF NOT EXISTS public.scammer_registry (
    id                BIGSERIAL PRIMARY KEY,
    telegram_user_id  BIGINT,
    username_history  JSONB NOT NULL DEFAULT '[]'::jsonb,
    wallet_numbers    JSONB NOT NULL DEFAULT '[]'::jsonb,
    scam_pattern      TEXT,
    evidence          TEXT,
    added_by          BIGINT NOT NULL,
    is_active         BOOLEAN NOT NULL DEFAULT TRUE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_scammer_registry_uid
    ON public.scammer_registry (telegram_user_id) WHERE is_active = TRUE;

-- 8. Comprehensive Audit Log (Who, When, What)
CREATE TABLE IF NOT EXISTS public.escrow_audit_logs (
    id             BIGSERIAL PRIMARY KEY,
    actor_user_id  BIGINT NOT NULL,
    actor_role     TEXT NOT NULL,
    action         TEXT NOT NULL,
    entity_type    TEXT NOT NULL,
    entity_id      TEXT,
    details        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_escrow_audit_logs_created
    ON public.escrow_audit_logs (created_at DESC);
