-- ============================================================================
-- NexaPilot Phase 2: Escrow Upgrades + Trust System + Rose-Like Group Controls
-- 100% Idempotent SQL Migration — Auto-runs on startup via db_migrator.py.
-- Safe to re-run; preserves all existing Phase 1 data.
-- Security: NEVER stores wallet passwords or PINs.
-- ============================================================================

-- 1. Extend escrow_deals with fee payer, buyer payable, partial payment & dispute resolution fields
ALTER TABLE public.escrow_deals
    ADD COLUMN IF NOT EXISTS fee_payer TEXT NOT NULL DEFAULT 'seller',
    ADD COLUMN IF NOT EXISTS buyer_total_payable NUMERIC(12,2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS buyer_fee_amount NUMERIC(12,2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS seller_fee_amount NUMERIC(12,2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS received_amount NUMERIC(12,2),
    ADD COLUMN IF NOT EXISTS payment_status_note TEXT,
    ADD COLUMN IF NOT EXISTS dispute_resolution TEXT,
    ADD COLUMN IF NOT EXISTS dispute_buyer_refund NUMERIC(12,2),
    ADD COLUMN IF NOT EXISTS dispute_seller_payout NUMERIC(12,2),
    ADD COLUMN IF NOT EXISTS dispute_resolved_by JSONB;

-- Allow 'payment_partial' status in Postgres CHECK constraint (idempotent)
DO $$
DECLARE
    con_name TEXT;
BEGIN
    SELECT c.conname INTO con_name
    FROM pg_constraint c
    JOIN pg_class t ON c.conrelid = t.oid
    JOIN pg_namespace n ON t.relnamespace = n.oid
    WHERE n.nspname = 'public'
      AND t.relname = 'escrow_deals'
      AND c.contype = 'c'
      AND pg_get_constraintdef(c.oid) LIKE '%payment_submitted%'
    LIMIT 1;

    IF con_name IS NOT NULL THEN
        EXECUTE format('ALTER TABLE public.escrow_deals DROP CONSTRAINT %I', con_name);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'escrow_deals_status_check_v2'
    ) THEN
        ALTER TABLE public.escrow_deals
            ADD CONSTRAINT escrow_deals_status_check_v2 CHECK (status IN (
                'created',
                'admin_assigned',
                'awaiting_payment',
                'payment_submitted',
                'payment_partial',
                'admin_approved',
                'delivered',
                'buyer_confirmed',
                'released',
                'completed',
                'disputed',
                'refunded',
                'cancelled',
                'expired'
            ));
    END IF;
END $$;

-- 2. Extend escrow_admins with trust score & rating counters
ALTER TABLE public.escrow_admins
    ADD COLUMN IF NOT EXISTS completed_deals_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS disputed_deals_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS trust_score NUMERIC(5,2) NOT NULL DEFAULT 50.00,
    ADD COLUMN IF NOT EXISTS avg_rating NUMERIC(3,2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS ratings_count INTEGER NOT NULL DEFAULT 0;

-- 3. Post-Deal Ratings (1-5 stars + comment, shown on future deals)
CREATE TABLE IF NOT EXISTS public.escrow_ratings (
    id              BIGSERIAL PRIMARY KEY,
    deal_id         TEXT NOT NULL,
    rater_id        BIGINT NOT NULL,
    rater_role      TEXT NOT NULL CHECK (rater_role IN ('buyer', 'seller')),
    target_user_id  BIGINT NOT NULL,
    target_role     TEXT NOT NULL CHECK (target_role IN ('buyer', 'seller', 'admin')),
    stars           INTEGER NOT NULL CHECK (stars >= 1 AND stars <= 5),
    comment         TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (deal_id, rater_id, target_user_id)
);

CREATE INDEX IF NOT EXISTS idx_escrow_ratings_target
    ON public.escrow_ratings (target_user_id, created_at DESC);

-- 4. Multi-Admin / Owner Dispute Votes (holding admin CANNOT decide alone)
CREATE TABLE IF NOT EXISTS public.escrow_dispute_votes (
    id                     BIGSERIAL PRIMARY KEY,
    deal_id                TEXT NOT NULL,
    voter_id               BIGINT NOT NULL,
    voter_role             TEXT NOT NULL CHECK (voter_role IN ('owner', 'admin')),
    decision               TEXT NOT NULL CHECK (decision IN ('release', 'refund', 'partial')),
    partial_buyer_amount   NUMERIC(12,2),
    partial_seller_amount  NUMERIC(12,2),
    reason                 TEXT NOT NULL,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (deal_id, voter_id)
);

CREATE INDEX IF NOT EXISTS idx_escrow_dispute_votes_deal
    ON public.escrow_dispute_votes (deal_id, created_at ASC);

-- 5. Forwarded SMS/Notification Payment Match Suggestions (manual Approve required)
CREATE TABLE IF NOT EXISTS public.escrow_payment_matches (
    id                BIGSERIAL PRIMARY KEY,
    admin_id          BIGINT NOT NULL,
    raw_text          TEXT NOT NULL,
    extracted_trx_id  TEXT,
    extracted_amount  NUMERIC(12,2),
    extracted_method  TEXT,
    matched_deal_id   TEXT,
    match_status      TEXT NOT NULL DEFAULT 'suggested',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_escrow_payment_matches_admin
    ON public.escrow_payment_matches (admin_id, created_at DESC);

-- 6. Rose-Replacement Group Settings (welcome, rules, locks, antiflood, captcha, federation)
CREATE TABLE IF NOT EXISTS public.group_settings (
    group_chat_id         BIGINT PRIMARY KEY,
    welcome_text          TEXT,
    rules_text            TEXT,
    antiflood_enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    antiflood_limit       INTEGER NOT NULL DEFAULT 5,
    antiflood_window_sec  INTEGER NOT NULL DEFAULT 8,
    link_lock             BOOLEAN NOT NULL DEFAULT FALSE,
    forward_lock          BOOLEAN NOT NULL DEFAULT FALSE,
    captcha_enabled       BOOLEAN NOT NULL DEFAULT FALSE,
    federation_id         TEXT,
    context_ai_enabled    BOOLEAN NOT NULL DEFAULT TRUE,
    updated_by            BIGINT,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 7. Group Notes (/save, #note, /notes)
CREATE TABLE IF NOT EXISTS public.group_notes (
    id             BIGSERIAL PRIMARY KEY,
    group_chat_id  BIGINT NOT NULL,
    note_name      TEXT NOT NULL,
    content        TEXT NOT NULL,
    created_by     BIGINT NOT NULL,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (group_chat_id, note_name)
);

CREATE INDEX IF NOT EXISTS idx_group_notes_group
    ON public.group_notes (group_chat_id);

-- 8. Group Keyword Filters (/filter, /stopfilter)
CREATE TABLE IF NOT EXISTS public.group_filters (
    id             BIGSERIAL PRIMARY KEY,
    group_chat_id  BIGINT NOT NULL,
    keyword        TEXT NOT NULL,
    reply_text     TEXT NOT NULL,
    created_by     BIGINT NOT NULL,
    is_active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (group_chat_id, keyword)
);

CREATE INDEX IF NOT EXISTS idx_group_filters_group
    ON public.group_filters (group_chat_id, is_active);

-- 9. New Member Captcha / Verify Challenges
CREATE TABLE IF NOT EXISTS public.group_captcha_challenges (
    id               BIGSERIAL PRIMARY KEY,
    group_chat_id    BIGINT NOT NULL,
    user_id          BIGINT NOT NULL,
    question         TEXT NOT NULL,
    expected_answer  TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending',
    expires_at       TIMESTAMPTZ NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_group_captcha_pending
    ON public.group_captcha_challenges (group_chat_id, user_id, status);

-- 10. Federation Registry (Cross-Group Scammer Ban Sync)
CREATE TABLE IF NOT EXISTS public.group_federations (
    id                TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    owner_id          BIGINT NOT NULL,
    linked_group_ids  JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
