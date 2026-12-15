-- ============================================================================
-- NexaPilot Group Onboarding, Paid Plans & Per-Group Control Panel Migration
-- Auto-runs idempotently on startup via db_migrator.py. Safe to re-run.
-- Security: NEVER stores PINs, passwords, OTPs, or full wallet numbers in logs.
-- ============================================================================

-- 1. Configurable Group Plan Catalogue (Platform Owner editable defaults)
CREATE TABLE IF NOT EXISTS public.group_plan_catalogue (
    plan_code           TEXT PRIMARY KEY,
    display_name_bn     TEXT NOT NULL,
    display_name_en     TEXT NOT NULL,
    price_bdt           NUMERIC(12, 2) NOT NULL DEFAULT 0,
    duration_days       INTEGER NOT NULL DEFAULT 30,
    max_groups          INTEGER NOT NULL DEFAULT 1,
    max_escrow_admins   INTEGER NOT NULL DEFAULT 1,
    monthly_deal_limit  INTEGER NOT NULL DEFAULT 30,
    monthly_ai_limit    INTEGER NOT NULL DEFAULT 200,
    watchlist_limit     INTEGER NOT NULL DEFAULT 10,
    features            JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    is_default_seed     BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Seed sensible editable defaults (ON CONFLICT DO NOTHING preserves owner edits!)
INSERT INTO public.group_plan_catalogue (
    plan_code, display_name_bn, display_name_en, price_bdt, duration_days,
    max_groups, max_escrow_admins, monthly_deal_limit, monthly_ai_limit, watchlist_limit, features, is_default_seed
) VALUES
(
    'trial', 'ফ্রি ট্রায়াল (৭ দিন)', 'Free Trial (7 Days)', 0, 7,
    1, 1, 30, 200, 10,
    '{"escrow": true, "rules_ai": true, "accounting": true, "csv_export": false, "advanced_mod": false, "federation": false, "custom_fee_payer": true}'::jsonb,
    TRUE
),
(
    'basic', 'বেসিক প্ল্যান', 'Basic Plan', 299, 30,
    1, 2, 150, 1000, 30,
    '{"escrow": true, "rules_ai": true, "accounting": true, "csv_export": false, "advanced_mod": false, "federation": false, "custom_fee_payer": true}'::jsonb,
    TRUE
),
(
    'pro', 'প্রো প্ল্যান', 'Pro Plan', 799, 30,
    3, 6, 600, 4000, 100,
    '{"escrow": true, "rules_ai": true, "accounting": true, "csv_export": true, "advanced_mod": true, "federation": false, "priority_ai": true, "custom_fee_payer": true}'::jsonb,
    TRUE
),
(
    'business', 'বিজনেস প্ল্যান', 'Business Plan', 1999, 30,
    10, 20, 3000, 15000, 500,
    '{"escrow": true, "rules_ai": true, "accounting": true, "csv_export": true, "advanced_mod": true, "federation": true, "priority_ai": true, "custom_fee_payer": true}'::jsonb,
    TRUE
)
ON CONFLICT (plan_code) DO NOTHING;

-- 2. Per-Group Active Subscription & Usage Counters
CREATE TABLE IF NOT EXISTS public.group_subscriptions (
    group_chat_id       BIGINT PRIMARY KEY,
    plan_code           TEXT NOT NULL DEFAULT 'trial',
    status              TEXT NOT NULL DEFAULT 'pending',
    started_at          TIMESTAMPTZ,
    expires_at          TIMESTAMPTZ,
    grace_until         TIMESTAMPTZ,
    claimed_by_user_id  BIGINT,
    trial_used          BOOLEAN NOT NULL DEFAULT FALSE,
    usage_deals_month   INTEGER NOT NULL DEFAULT 0,
    usage_ai_month      INTEGER NOT NULL DEFAULT 0,
    usage_month_key     TEXT,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 3. Manual TrxID Group Plan Billing Payments (NEVER auto-activates!)
CREATE TABLE IF NOT EXISTS public.group_billing_payments (
    payment_id          TEXT PRIMARY KEY,
    group_chat_id       BIGINT NOT NULL,
    payer_user_id       BIGINT NOT NULL,
    plan_code           TEXT NOT NULL,
    amount_bdt          NUMERIC(12, 2) NOT NULL,
    payment_method      TEXT NOT NULL DEFAULT 'bkash',
    trx_id              TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending',
    reviewed_by         BIGINT,
    review_note         TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    reviewed_at         TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_group_billing_payments_group
    ON public.group_billing_payments (group_chat_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_group_billing_payments_status
    ON public.group_billing_payments (status, created_at DESC);

-- 4. Resumable Per-Group Onboarding & Setup Wizard State
CREATE TABLE IF NOT EXISTS public.group_onboarding_states (
    group_chat_id       BIGINT PRIMARY KEY,
    group_title         TEXT,
    group_username      TEXT,
    status              TEXT NOT NULL DEFAULT 'pending_owner_verification',
    added_by_user_id    BIGINT,
    owner_user_id       BIGINT,
    current_step        TEXT NOT NULL DEFAULT 'verify_owner',
    wizard_data         JSONB NOT NULL DEFAULT '{}'::jsonb,
    bot_permissions_ok  BOOLEAN NOT NULL DEFAULT FALSE,
    missing_permissions JSONB NOT NULL DEFAULT '[]'::jsonb,
    launch_announced    BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. Per-Group Control Panel Role & Granular Permissions
CREATE TABLE IF NOT EXISTS public.group_panel_permissions (
    group_chat_id         BIGINT NOT NULL,
    user_id               BIGINT NOT NULL,
    role                  TEXT NOT NULL DEFAULT 'admin',
    can_view_accounting   BOOLEAN NOT NULL DEFAULT TRUE,
    can_manage_deals      BOOLEAN NOT NULL DEFAULT TRUE,
    can_manage_rules      BOOLEAN NOT NULL DEFAULT FALSE,
    can_manage_moderation BOOLEAN NOT NULL DEFAULT TRUE,
    can_manage_settings   BOOLEAN NOT NULL DEFAULT FALSE,
    can_manage_admins     BOOLEAN NOT NULL DEFAULT FALSE,
    granted_by            BIGINT,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (group_chat_id, user_id)
);
