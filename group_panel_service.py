from __future__ import annotations

import csv
import io
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from admin_notifications import AdminNotificationService, mask_wallets_in_text
from escrow_service import (
    DEFAULT_FEE_PERCENT,
    FLAT_FEE_AMOUNT_BDT,
    FLAT_FEE_THRESHOLD_BDT,
    EscrowPermissionError,
    EscrowService,
    EscrowValidationError,
    format_user_mention,
    mask_bd_wallet,
    normalize_bd_wallet,
    normalize_trx_id,
)
from group_agent_brain import PerGroupSmartAgent, sanitize_user_reply
from group_moderation import GroupModerationService

logger = logging.getLogger("nexapilot.group_panel")

GRACE_PERIOD_DAYS = 3

# Default editable plan catalogue (Platform Owner can edit prices/limits anytime!)
DEFAULT_PLAN_CATALOGUE: dict[str, dict[str, Any]] = {
    "trial": {
        "plan_code": "trial",
        "display_name_bn": "ফ্রি ট্রায়াল (৭ দিন)",
        "display_name_en": "Free Trial (7 Days)",
        "price_bdt": 0.0,
        "duration_days": 7,
        "max_groups": 1,
        "max_escrow_admins": 1,
        "monthly_deal_limit": 30,
        "monthly_ai_limit": 200,
        "watchlist_limit": 10,
        "features": {
            "escrow": True,
            "rules_ai": True,
            "accounting": True,
            "csv_export": False,
            "advanced_mod": False,
            "federation": False,
            "custom_fee_payer": True,
        },
        "is_active": True,
        "is_default_seed": True,
    },
    "basic": {
        "plan_code": "basic",
        "display_name_bn": "বেসিক প্ল্যান",
        "display_name_en": "Basic Plan",
        "price_bdt": 299.0,
        "duration_days": 30,
        "max_groups": 1,
        "max_escrow_admins": 2,
        "monthly_deal_limit": 150,
        "monthly_ai_limit": 1000,
        "watchlist_limit": 30,
        "features": {
            "escrow": True,
            "rules_ai": True,
            "accounting": True,
            "csv_export": False,
            "advanced_mod": False,
            "federation": False,
            "custom_fee_payer": True,
        },
        "is_active": True,
        "is_default_seed": True,
    },
    "pro": {
        "plan_code": "pro",
        "display_name_bn": "প্রো প্ল্যান",
        "display_name_en": "Pro Plan",
        "price_bdt": 799.0,
        "duration_days": 30,
        "max_groups": 3,
        "max_escrow_admins": 6,
        "monthly_deal_limit": 600,
        "monthly_ai_limit": 4000,
        "watchlist_limit": 100,
        "features": {
            "escrow": True,
            "rules_ai": True,
            "accounting": True,
            "csv_export": True,
            "advanced_mod": True,
            "federation": False,
            "priority_ai": True,
            "custom_fee_payer": True,
        },
        "is_active": True,
        "is_default_seed": True,
    },
    "business": {
        "plan_code": "business",
        "display_name_bn": "বিজনেস প্ল্যান",
        "display_name_en": "Business Plan",
        "price_bdt": 1999.0,
        "duration_days": 30,
        "max_groups": 10,
        "max_escrow_admins": 20,
        "monthly_deal_limit": 3000,
        "monthly_ai_limit": 15000,
        "watchlist_limit": 500,
        "features": {
            "escrow": True,
            "rules_ai": True,
            "accounting": True,
            "csv_export": True,
            "advanced_mod": True,
            "federation": True,
            "priority_ai": True,
            "custom_fee_payer": True,
        },
        "is_active": True,
        "is_default_seed": True,
    },
}

REQUIRED_BOT_PERMS: tuple[tuple[str, str, str], ...] = (
    ("can_delete_messages", "Delete Messages", "স্প্যাম/ভুয়া লিংক ও ক্ষতিকর মেসেজ মুছে ফেলার জন্য"),
    ("can_restrict_members", "Ban / Restrict Users", "স্ক্যামার বা নিয়ম ভঙ্গকারীকে মিউট/কিক/ব্যান করার জন্য"),
    ("can_pin_messages", "Pin Messages", "গ্রুপের নিয়ম ও গুরুত্বপূর্ণ ডিল ঘোষণা পিন করার জন্য"),
)

WIZARD_STEPS: tuple[str, ...] = (
    "group_info",
    "language_tone",
    "plan_confirm",
    "fee_policy",
    "rules_template",
    "escrow_admins",
    "notifications",
    "moderation",
    "welcome_preview",
    "test_and_launch",
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _month_key(dt: datetime | None = None) -> str:
    d = dt or _now_utc()
    return d.strftime("%Y-%m")


def _parse_iso(raw: Any) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


class GroupPanelService:
    """
    Unified Backend for NexaPilot Group Onboarding, Configurable Paid Plans, Manual TrxID Billing,
    Existing Group Claiming (@tedtbuysell), and Per-Group Control Panel (Bot + Mini App).

    Security & Isolation Invariants:
    - Every panel API/action verifies user role for THAT specific group server-side.
    - Group Owner (Telegram creator) is Master with full access.
    - Telegram Admins get ONLY permissions granted by Owner in `group_panel_permissions`.
    - Ordinary members NEVER get panel access (403 / polite refusal).
    - Billing payments NEVER auto-activate — platform owner must manually Approve TrxID.
    - Wallets are ALWAYS masked in public group & logs; NEVER stores PIN/password/OTP.
    """

    def __init__(
        self,
        *,
        escrow_service: EscrowService,
        moderation_service: GroupModerationService,
        group_agent: PerGroupSmartAgent | None = None,
        notifier: AdminNotificationService | None = None,
        bot_username: str = "NexaPilotAppBot",
    ) -> None:
        self.esc = escrow_service
        self.mod = moderation_service
        self.store = escrow_service.store
        self.group_agent = group_agent
        self.notifier = notifier
        self.bot_username = str(bot_username or "NexaPilotAppBot").lstrip("@")

        # In-memory mirrors (also synced to Supabase tables when SupabaseEscrowStore is active)
        self._plans: dict[str, dict[str, Any]] = {
            k: {**v, "features": dict(v["features"])} for k, v in DEFAULT_PLAN_CATALOGUE.items()
        }
        self._subscriptions: dict[int, dict[str, Any]] = {}
        self._billing_payments: dict[str, dict[str, Any]] = {}
        self._onboarding: dict[int, dict[str, Any]] = {}
        self._panel_perms: dict[tuple[int, int], dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Low-level dual-mode storage helpers (Supabase if available + Memory)
    # ------------------------------------------------------------------

    def _has_supabase(self) -> bool:
        return hasattr(self.store, "_table") and callable(getattr(self.store, "_table", None))

    def _sb_upsert(self, table: str, payload: dict[str, Any], on_conflict: str | None = None) -> None:
        if not self._has_supabase():
            return
        try:
            q = self.store._table(table)
            if on_conflict:
                q.upsert(payload, on_conflict=on_conflict).execute()
            else:
                q.upsert(payload).execute()
        except Exception as exc:
            logger.debug("Supabase upsert skipped (%s): %s", table, exc)

    def _sb_select_all(self, table: str) -> list[dict[str, Any]]:
        if not self._has_supabase():
            return []
        try:
            resp = self.store._table(table).select("*").execute()
            return list(resp.data or [])
        except Exception as exc:
            logger.debug("Supabase select skipped (%s): %s", table, exc)
            return []

    # ------------------------------------------------------------------
    # 1. Home Menu Text & Add-to-Group Deep Link
    # ------------------------------------------------------------------

    def get_home_intro_bn(self) -> str:
        return (
            "🤖 NexaPilot — টেলিগ্রাম কেনাবেচা গ্রুপের স্মার্ট Buy-Sell Escrow মাধ্যম ও এজেন্ট।\n"
            "ক্রেতা ও বিক্রেতার ডিল গ্রুপের ভিতরেই নিরাপদে হয়, ভেরিফাইড অ্যাডমিন টাকা ধরে রাখেন, "
            "আর NexaPilot ডিলের ধাপ, সঠিক ফি, হিসাব-নিকাশ, গ্রুপের নিয়ম, মডারেশন ও প্রাইভেট অ্যাডমিন নোটিফিকেশন পরিচালনা করে।"
        )

    def build_add_to_group_link(self, plan_code: str = "trial") -> dict[str, Any]:
        bot_u = self.bot_username.lstrip("@") or "NexaPilotAppBot"
        perms_param = "delete_messages+restrict_users+pin_messages+manage_chat"
        url = f"https://t.me/{bot_u}?startgroup=setup_{plan_code}&admin={perms_param}"
        perm_reasons = [
            {"key": k, "label": lbl, "reason_bn": reason}
            for k, lbl, reason in REQUIRED_BOT_PERMS
        ]
        guide_bn = (
            "➕ আপনার কেনাবেচা গ্রুপে NexaPilot যুক্ত করতে নিচের বাটনে চাপুন এবং Admin হিসেবে যোগ করুন:\n"
            + "\n".join(f"• {lbl}: {reason}" for _, lbl, reason in REQUIRED_BOT_PERMS)
            + "\n\nযুক্ত করার পর গ্রুপ ওনার/অ্যাডমিন হিসেবে নিচের সেটআপ উইজার্ড সম্পূর্ণ করলে আপনার প্রাইভেট কন্ট্রোল প্যানেল চালু হয়ে যাবে।"
        )
        return {
            "add_group_url": url,
            "plan_code": plan_code,
            "permissions": perm_reasons,
            "guide_bn": guide_bn,
        }

    # ------------------------------------------------------------------
    # 2. Configurable Plan Catalogue (Platform Owner Editable!)
    # ------------------------------------------------------------------

    async def list_plans(self, *, only_active: bool = True) -> list[dict[str, Any]]:
        if self._has_supabase():
            rows = self._sb_select_all("group_plan_catalogue")
            for r in rows:
                code = str(r.get("plan_code") or "").strip().lower()
                if code:
                    self._plans[code] = {
                        **self._plans.get(code, {}),
                        **r,
                        "price_bdt": float(r.get("price_bdt") or 0),
                    }
        order = ("trial", "basic", "pro", "business")
        plans = [self._plans[k] for k in order if k in self._plans]
        for k, v in self._plans.items():
            if k not in order:
                plans.append(v)
        if only_active:
            plans = [p for p in plans if p.get("is_active", True)]
        return plans

    async def update_plan_config(
        self, *, platform_owner_id: int, plan_code: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        if not self.esc.is_owner(platform_owner_id):
            raise EscrowPermissionError("শুধুমাত্র প্ল্যাটফর্ম ওনার প্ল্যানের মূল্য বা লিমিট পরিবর্তন করতে পারবেন।")
        code = str(plan_code or "").strip().lower()
        if code not in self._plans:
            raise EscrowValidationError(f"Unknown plan_code '{plan_code}'.")
        allowed_fields = {
            "display_name_bn", "display_name_en", "price_bdt", "duration_days",
            "max_groups", "max_escrow_admins", "monthly_deal_limit", "monthly_ai_limit",
            "watchlist_limit", "features", "is_active",
        }
        cur = dict(self._plans[code])
        for k, v in updates.items():
            if k in allowed_fields and v is not None:
                cur[k] = float(v) if k == "price_bdt" else v
        cur["is_default_seed"] = False
        cur["updated_at"] = _now_utc().isoformat()
        self._plans[code] = cur
        self._sb_upsert("group_plan_catalogue", cur, on_conflict="plan_code")
        await self._audit(platform_owner_id, "platform_owner", "plan_config_updated", code, {"updates": updates})
        return cur

    # ------------------------------------------------------------------
    # 3. Onboarding, Verification Gate, Permission Check & Existing Group Claim
    # ------------------------------------------------------------------

    @staticmethod
    def evaluate_bot_permissions(bot_permissions: dict[str, Any] | None) -> tuple[bool, list[dict[str, str]]]:
        bp = bot_permissions or {}
        missing: list[dict[str, str]] = []
        for key, label, reason_bn in REQUIRED_BOT_PERMS:
            if not bp.get(key, False):
                missing.append({"key": key, "label": label, "reason_bn": reason_bn})
        return len(missing) == 0, missing

    async def _sync_admins_into_profile(
        self,
        group_chat_id: int,
        group_title: str,
        group_username: str | None,
        synced_admins: list[dict[str, Any]] | None,
        bot_permissions: dict[str, Any] | None,
    ) -> dict[str, Any]:
        gid = int(group_chat_id)
        existing = await self.store.get_group_agent_profile(gid) or {}
        owner_id = existing.get("telegram_owner_id")
        tg_admins = list(existing.get("telegram_admins") or [])
        bp = dict(existing.get("bot_permissions") or {})

        if synced_admins is not None:
            tg_admins = []
            for a in synced_admins:
                uid = a.get("user_id")
                if uid is None:
                    continue
                is_owner = str(a.get("status") or "").lower() in ("creator", "owner") or bool(a.get("is_owner"))
                if is_owner:
                    owner_id = int(uid)
                if not a.get("is_bot"):
                    tg_admins.append(
                        {
                            "user_id": int(uid),
                            "username": str(a.get("username") or "").lstrip("@") or None,
                            "display_name": str(a.get("display_name") or "").strip() or None,
                            "status": "owner" if is_owner else "administrator",
                            "is_owner": is_owner,
                        }
                    )
        if bot_permissions is not None:
            bp = dict(bot_permissions)

        prof = await self.store.upsert_group_agent_profile(
            gid,
            {
                "group_title": group_title or existing.get("group_title") or f"Group {gid}",
                "group_username": group_username or existing.get("group_username"),
                "telegram_owner_id": owner_id,
                "telegram_admins": tg_admins,
                "bot_permissions": bp,
                "admins_synced_at": _now_utc().isoformat(),
            },
        )
        # Seed owner master panel permission automatically
        if owner_id is not None:
            self._set_panel_perm(
                gid,
                int(owner_id),
                role="owner",
                can_view_accounting=True,
                can_manage_deals=True,
                can_manage_rules=True,
                can_manage_moderation=True,
                can_manage_settings=True,
                can_manage_admins=True,
                granted_by=int(owner_id),
            )
        return prof

    def _set_panel_perm(
        self,
        group_chat_id: int,
        user_id: int,
        *,
        role: str = "admin",
        can_view_accounting: bool = True,
        can_manage_deals: bool = True,
        can_manage_rules: bool = False,
        can_manage_moderation: bool = True,
        can_manage_settings: bool = False,
        can_manage_admins: bool = False,
        granted_by: int | None = None,
    ) -> dict[str, Any]:
        rec = {
            "group_chat_id": int(group_chat_id),
            "user_id": int(user_id),
            "role": role,
            "can_view_accounting": bool(can_view_accounting),
            "can_manage_deals": bool(can_manage_deals),
            "can_manage_rules": bool(can_manage_rules),
            "can_manage_moderation": bool(can_manage_moderation),
            "can_manage_settings": bool(can_manage_settings),
            "can_manage_admins": bool(can_manage_admins),
            "granted_by": int(granted_by) if granted_by is not None else None,
            "updated_at": _now_utc().isoformat(),
        }
        self._panel_perms[(int(group_chat_id), int(user_id))] = rec
        self._sb_upsert("group_panel_permissions", rec, on_conflict="group_chat_id,user_id")
        return rec

    async def on_bot_added_to_group(
        self,
        *,
        group_chat_id: int,
        group_title: str,
        group_username: str | None = None,
        added_by_user_id: int | None = None,
        is_anonymous: bool = False,
        synced_admins: list[dict[str, Any]] | None = None,
        bot_permissions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Called when NexaPilot is added to a group or promoted.
        - Syncs Telegram Owner/Admins + bot permissions.
        - If a normal member (or anonymous) added the bot: keeps group INACTIVE (`pending_owner_verification`),
          does NOT grant panel/escrow to the member, posts short group guidance, and DM-notifies known owner/admins!
        - If verified Telegram Owner/Admin added the bot: starts resumable setup wizard!
        """
        gid = int(group_chat_id)
        prof = await self._sync_admins_into_profile(gid, group_title, group_username, synced_admins, bot_permissions)
        perms_ok, missing = self.evaluate_bot_permissions(prof.get("bot_permissions"))
        owner_uid = prof.get("telegram_owner_id")
        tg_admin_ids = [int(a["user_id"]) for a in (prof.get("telegram_admins") or []) if a.get("user_id")]

        adder_is_verified_admin = (
            not is_anonymous
            and added_by_user_id is not None
            and (int(added_by_user_id) in tg_admin_ids or int(added_by_user_id) == int(owner_uid or -1) or self.esc.is_owner(int(added_by_user_id)))
        )

        if not adder_is_verified_admin:
            state = {
                "group_chat_id": gid,
                "group_title": prof.get("group_title"),
                "group_username": prof.get("group_username"),
                "status": "pending_owner_verification",
                "added_by_user_id": added_by_user_id,
                "owner_user_id": owner_uid,
                "current_step": "verify_owner",
                "wizard_data": {},
                "bot_permissions_ok": perms_ok,
                "missing_permissions": missing,
                "launch_announced": False,
                "updated_at": _now_utc().isoformat(),
            }
            self._onboarding[gid] = state
            self._sb_upsert("group_onboarding_states", state, on_conflict="group_chat_id")
            await self._audit(int(added_by_user_id or 0), "member", "bot_added_by_non_admin_pending", gid, {"missing_perms": [m["key"] for m in missing]})

            if self.notifier is not None and tg_admin_ids:
                await self.notifier.notify_admins(
                    group_chat_id=gid,
                    group_title=str(prof.get("group_title") or group_title),
                    event_type="setup_pending_owner",
                    target_admin_ids=tg_admin_ids,
                    message_text=(
                        f"👋 {prof.get('group_title')}-এ NexaPilot যুক্ত করা হয়েছে, তবে সেটআপ এখনো অসম্পূর্ণ।\n"
                        f"গ্রুপ ওনার বা ভেরিফাইড অ্যাডমিন হিসেবে @{self.bot_username}-এ ঢুকে 'আমার গ্রুপসমূহ' থেকে সেটআপ চালু করুন।"
                    ),
                )

            return {
                "status": "pending_owner_verification",
                "panel_enabled_for_adder": False,
                "escrow_active": False,
                "onboarding": state,
                "group_message_bn": (
                    f"👋 ধন্যবাদ! আমি NexaPilot, এই {prof.get('group_title')} গ্রুপে যুক্ত হয়েছি।\n"
                    f"নিরাপত্তার জন্য গ্রুপের ওনার বা ভেরিফাইড অ্যাডমিন @{self.bot_username}-এ গিয়ে সেটআপ সম্পূর্ণ না করা পর্যন্ত Escrow ও কন্ট্রোল প্যানেল বন্ধ থাকবে।"
                ),
            }

        # Verified Owner/Admin added the bot -> start/resume setup wizard!
        state = {
            "group_chat_id": gid,
            "group_title": prof.get("group_title"),
            "group_username": prof.get("group_username"),
            "status": "setup_in_progress",
            "added_by_user_id": int(added_by_user_id),
            "owner_user_id": owner_uid or int(added_by_user_id),
            "current_step": "group_info",
            "wizard_data": {
                "group_title": prof.get("group_title"),
                "category": "buy_sell",
                "language": "bn",
                "tone": "friendly",
                "fee_payer": "seller",
            },
            "bot_permissions_ok": perms_ok,
            "missing_permissions": missing,
            "launch_announced": False,
            "updated_at": _now_utc().isoformat(),
        }
        self._onboarding[gid] = state
        self._sb_upsert("group_onboarding_states", state, on_conflict="group_chat_id")
        await self._audit(int(added_by_user_id), "owner" if int(added_by_user_id) == int(owner_uid or -1) else "admin", "group_onboarding_started", gid, {"perms_ok": perms_ok})

        if self.notifier is not None:
            perm_warn = (
                "\n⚠️ কিছু অ্যাডমিন পারমিশন বাকি আছে: " + ", ".join(m["label"] for m in missing)
                if missing
                else "\n✅ প্রয়োজনীয় সব অ্যাডমিন পারমিশন ঠিক আছে!"
            )
            await self.notifier.notify_admins(
                group_chat_id=gid,
                group_title=str(prof.get("group_title") or group_title),
                event_type="setup_started",
                target_admin_ids=[int(added_by_user_id)],
                message_text=f"🚀 {prof.get('group_title')}-এর সেটআপ উইজার্ড প্রস্তুত!{perm_warn}\nনিচের প্যানেল থেকে ধাপে ধাপে চালু করুন।",
            )

        return {
            "status": "setup_in_progress",
            "panel_enabled_for_adder": True,
            "bot_permissions_ok": perms_ok,
            "missing_permissions": missing,
            "onboarding": state,
        }

    async def claim_existing_group(
        self,
        *,
        group_chat_id: int,
        actor_user_id: int,
        group_title: str = "",
        group_username: str | None = None,
        synced_admins: list[dict[str, Any]] | None = None,
        bot_permissions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Claim an existing group (like @tedtbuysell):
        - Syncs Telegram roles without losing ANY existing rules, deals, or history!
        - Verifies actor is Telegram Owner/Admin (non-anonymous).
        - Assigns Free Trial automatically if no subscription exists yet.
        """
        gid = int(group_chat_id)
        prof = await self._sync_admins_into_profile(gid, group_title, group_username, synced_admins, bot_permissions)
        auth = await self.authorize_group_panel(gid, actor_user_id)
        perms_ok, missing = self.evaluate_bot_permissions(prof.get("bot_permissions"))

        # Preserve existing deals, rules & profile — only assign Trial if no subscription exists yet
        sub = self._subscriptions.get(gid)
        if sub is None:
            sub = await self.activate_trial(gid, actor_user_id)

        existing_ob = self._onboarding.get(gid) or {}
        state = {
            "group_chat_id": gid,
            "group_title": prof.get("group_title"),
            "group_username": prof.get("group_username"),
            "status": "active" if perms_ok else "setup_in_progress",
            "added_by_user_id": existing_ob.get("added_by_user_id") or int(actor_user_id),
            "owner_user_id": prof.get("telegram_owner_id") or int(actor_user_id),
            "current_step": "test_and_launch" if perms_ok else "group_info",
            "wizard_data": existing_ob.get("wizard_data") or {"claimed_existing": True},
            "bot_permissions_ok": perms_ok,
            "missing_permissions": missing,
            "launch_announced": bool(existing_ob.get("launch_announced", False)),
            "updated_at": _now_utc().isoformat(),
        }
        self._onboarding[gid] = state
        self._sb_upsert("group_onboarding_states", state, on_conflict="group_chat_id")
        await self._audit(actor_user_id, auth["role"], "existing_group_claimed", gid, {"plan": sub["plan_code"], "perms_ok": perms_ok})

        return {
            "ok": True,
            "claimed": True,
            "role": auth["role"],
            "profile": prof,
            "subscription": sub,
            "onboarding": state,
            "bot_permissions_ok": perms_ok,
            "missing_permissions": missing,
        }

    async def recheck_bot_permissions(
        self,
        *,
        group_chat_id: int,
        actor_user_id: int,
        bot_permissions: dict[str, Any],
    ) -> dict[str, Any]:
        """Handler for 'ঠিক করেছি, আবার যাচাই করুন' button."""
        gid = int(group_chat_id)
        await self.authorize_group_panel(gid, actor_user_id)
        prof = await self.store.get_group_agent_profile(gid) or {"group_chat_id": gid}
        await self.store.upsert_group_agent_profile(gid, {"bot_permissions": dict(bot_permissions)})
        perms_ok, missing = self.evaluate_bot_permissions(bot_permissions)
        ob = dict(self._onboarding.get(gid) or {"group_chat_id": gid})
        ob["bot_permissions_ok"] = perms_ok
        ob["missing_permissions"] = missing
        ob["updated_at"] = _now_utc().isoformat()
        self._onboarding[gid] = ob
        self._sb_upsert("group_onboarding_states", ob, on_conflict="group_chat_id")
        msg_bn = (
            "✅ দারুণ! প্রয়োজনীয় সব অ্যাডমিন পারমিশন যাচাই হয়েছে। এখন সেটআপ চালিয়ে যান।"
            if perms_ok
            else "⚠️ এখনো এই পারমিশনগুলো বাকি আছে: " + ", ".join(m["label"] for m in missing) + "। দিয়ে আবার 'ঠিক করেছি, আবার যাচাই করুন' চাপুন।"
        )
        return {"ok": True, "bot_permissions_ok": perms_ok, "missing_permissions": missing, "message_bn": msg_bn}

    async def advance_wizard_step(
        self,
        *,
        group_chat_id: int,
        actor_user_id: int,
        step: str,
        step_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Resumable button-by-button setup wizard step saver."""
        gid = int(group_chat_id)
        auth = await self.authorize_group_panel(gid, actor_user_id, required_perm="can_manage_settings")
        ob = dict(
            self._onboarding.get(gid)
            or {
                "group_chat_id": gid,
                "status": "setup_in_progress",
                "owner_user_id": int(actor_user_id),
                "wizard_data": {},
            }
        )
        wdata = dict(ob.get("wizard_data") or {})
        wdata.update(step_data or {})
        idx = WIZARD_STEPS.index(step) if step in WIZARD_STEPS else 0
        next_step = WIZARD_STEPS[min(idx + 1, len(WIZARD_STEPS) - 1)]
        ob["wizard_data"] = wdata
        ob["current_step"] = next_step
        ob["updated_at"] = _now_utc().isoformat()
        self._onboarding[gid] = ob
        self._sb_upsert("group_onboarding_states", ob, on_conflict="group_chat_id")

        # Sync relevant wizard choices directly into group_agent_profiles
        prof_updates: dict[str, Any] = {}
        if wdata.get("group_title"):
            prof_updates["group_title"] = str(wdata["group_title"])
        if wdata.get("category"):
            prof_updates["purpose"] = str(wdata["category"])
        if wdata.get("language"):
            prof_updates["language_pref"] = str(wdata["language"])
        if wdata.get("tone"):
            prof_updates["tone"] = str(wdata["tone"])
        if wdata.get("welcome_text"):
            prof_updates["welcome_text"] = sanitize_user_reply(str(wdata["welcome_text"]))
        if wdata.get("rules_text"):
            prof_updates["rules_text"] = sanitize_user_reply(str(wdata["rules_text"]))
        if prof_updates:
            await self.store.upsert_group_agent_profile(gid, prof_updates)

        await self._audit(actor_user_id, auth["role"], "wizard_step_saved", gid, {"step": step, "next_step": next_step})
        return {"ok": True, "completed_step": step, "next_step": next_step, "onboarding": ob}

    async def activate_group(
        self,
        *,
        group_chat_id: int,
        actor_user_id: int,
        post_announcement: bool = False,
    ) -> dict[str, Any]:
        """Activate group after setup wizard & verification ('গ্রুপ চালু করুন')."""
        gid = int(group_chat_id)
        auth = await self.authorize_group_panel(gid, actor_user_id, required_perm="can_manage_settings")
        prof = await self.store.get_group_agent_profile(gid) or {"group_chat_id": gid, "group_title": f"Group {gid}"}
        perms_ok, missing = self.evaluate_bot_permissions(prof.get("bot_permissions"))
        if not perms_ok:
            return {
                "ok": False,
                "activated": False,
                "missing_permissions": missing,
                "message_bn": "⚠️ চালু করার আগে বটকে এই অ্যাডমিন পারমিশনগুলো দিন: " + ", ".join(m["label"] for m in missing),
            }

        sub = self._subscriptions.get(gid)
        if sub is None:
            sub = await self.activate_trial(gid, actor_user_id)

        ob = dict(self._onboarding.get(gid) or {"group_chat_id": gid})
        ob["status"] = "active"
        ob["current_step"] = "active"
        ob["bot_permissions_ok"] = True
        ob["missing_permissions"] = []
        ob["launch_announced"] = bool(post_announcement)
        ob["updated_at"] = _now_utc().isoformat()
        self._onboarding[gid] = ob
        self._sb_upsert("group_onboarding_states", ob, on_conflict="group_chat_id")

        gname = prof.get("group_title") or f"Group {gid}"
        announcement = (
            f"🚀 {gname} গ্রুপে এখন NexaPilot Buy-Sell Escrow এজেন্ট চালু হয়েছে!\n"
            f"নিরাপদে কেনাবেচা করতে কোনো কমান্ড বা আইডি নাম্বার লাগবে না — স্বাভাবিক বাংলা/Banglish-এ বলুন (যেমন: 'এই আইটেমটা কিনব')।"
            if post_announcement
            else ""
        )
        await self._audit(actor_user_id, auth["role"], "group_activated", gid, {"plan": sub["plan_code"], "announced": post_announcement})
        return {
            "ok": True,
            "activated": True,
            "subscription": sub,
            "onboarding": ob,
            "launch_announcement_bn": announcement,
        }

    # ------------------------------------------------------------------
    # 4. Trial, Manual TrxID Billing, Expiry/Grace & Plan Limit Enforcement
    # ------------------------------------------------------------------

    async def activate_trial(self, group_chat_id: int, actor_user_id: int) -> dict[str, Any]:
        gid = int(group_chat_id)
        await self.authorize_group_panel(gid, actor_user_id)
        existing = self._subscriptions.get(gid)
        if existing and existing.get("trial_used"):
            raise EscrowValidationError("এই গ্রুপের ফ্রি ট্রায়াল ইতিমধ্যে ব্যবহার করা হয়েছে। অনুগ্রহ করে একটি পেইড প্ল্যান বেছে নিন।")
        plan = self._plans["trial"]
        now = _now_utc()
        exp = now + timedelta(days=int(plan["duration_days"]))
        sub = {
            "group_chat_id": gid,
            "plan_code": "trial",
            "status": "trial",
            "started_at": now.isoformat(),
            "expires_at": exp.isoformat(),
            "grace_until": (exp + timedelta(days=GRACE_PERIOD_DAYS)).isoformat(),
            "claimed_by_user_id": int(actor_user_id),
            "trial_used": True,
            "usage_deals_month": 0,
            "usage_ai_month": 0,
            "usage_month_key": _month_key(now),
            "updated_at": now.isoformat(),
        }
        self._subscriptions[gid] = sub
        self._sb_upsert("group_subscriptions", sub, on_conflict="group_chat_id")
        await self._audit(actor_user_id, "owner", "group_trial_activated", gid, {"expires_at": sub["expires_at"]})
        return sub

    async def submit_plan_payment(
        self,
        *,
        group_chat_id: int,
        payer_user_id: int,
        plan_code: str,
        payment_method: str,
        amount_bdt: float,
        trx_id: str,
    ) -> dict[str, Any]:
        """Submit manual TrxID for group plan purchase/renewal. NEVER auto-activates!"""
        gid = int(group_chat_id)
        auth = await self.authorize_group_panel(gid, payer_user_id)
        code = str(plan_code or "").strip().lower()
        if code not in self._plans or code == "trial":
            raise EscrowValidationError("পেইড প্ল্যান বেছে নিন (basic, pro, অথবা business)।")
        clean_trx = normalize_trx_id(trx_id)
        if float(amount_bdt) <= 0:
            raise EscrowValidationError("সঠিক টাকার পরিমাণ দিন।")

        pid = f"PAY-{secrets.token_hex(3).upper()}"
        pay = {
            "payment_id": pid,
            "group_chat_id": gid,
            "payer_user_id": int(payer_user_id),
            "plan_code": code,
            "amount_bdt": float(amount_bdt),
            "payment_method": str(payment_method or "bkash").strip().lower(),
            "trx_id": clean_trx,
            "status": "pending",
            "reviewed_by": None,
            "review_note": None,
            "created_at": _now_utc().isoformat(),
            "reviewed_at": None,
        }
        self._billing_payments[pid] = pay
        self._sb_upsert("group_billing_payments", pay, on_conflict="payment_id")
        await self._audit(payer_user_id, auth["role"], "group_plan_payment_submitted", gid, {"payment_id": pid, "plan_code": code, "trx_id": clean_trx})

        if self.notifier is not None and self.esc._owner_ids:
            await self.notifier.notify_admins(
                group_chat_id=gid,
                group_title=f"Group {gid}",
                event_type="plan_payment_pending",
                target_admin_ids=list(self.esc._owner_ids),
                message_text=(
                    f"💳 নতুন প্ল্যান পেমেন্ট ভেরিফিকেশন পেন্ডিং!\n"
                    f"• Payment ID: {pid} | Group: {gid}\n"
                    f"• Plan: {code} | Amount: {amount_bdt:.0f} BDT ({pay['payment_method']})\n"
                    f"• TrxID: {clean_trx}\n"
                    f"👉 যাচাই করে ম্যানুয়ালি Approve/Reject করুন।"
                ),
            )
        return pay

    async def review_plan_payment(
        self,
        *,
        platform_owner_id: int,
        payment_id: str,
        approve: bool,
        note: str = "",
    ) -> dict[str, Any]:
        """Platform owner manually approves or rejects a pending group plan payment."""
        if not self.esc.is_owner(platform_owner_id):
            raise EscrowPermissionError("শুধুমাত্র প্ল্যাটফর্ম ওনার পেমেন্ট Approve বা Reject করতে পারবেন।")
        pid = str(payment_id or "").strip().upper()
        pay = self._billing_payments.get(pid)
        if pay is None:
            raise EscrowValidationError(f"Payment '{pid}' পাওয়া যায়নি।")
        if pay["status"] != "pending":
            raise EscrowValidationError(f"Payment '{pid}' ইতিমধ্যে '{pay['status']}' অবস্থায় আছে।")

        now = _now_utc()
        pay["status"] = "approved" if approve else "rejected"
        pay["reviewed_by"] = int(platform_owner_id)
        pay["review_note"] = note[:200] or None
        pay["reviewed_at"] = now.isoformat()
        self._sb_upsert("group_billing_payments", pay, on_conflict="payment_id")

        gid = int(pay["group_chat_id"])
        sub = None
        if approve:
            plan = self._plans.get(pay["plan_code"]) or self._plans["basic"]
            cur_sub = self._subscriptions.get(gid) or {}
            cur_exp = _parse_iso(cur_sub.get("expires_at"))
            base_dt = cur_exp if (cur_exp and cur_exp > now) else now
            new_exp = base_dt + timedelta(days=int(plan["duration_days"]))
            sub = {
                "group_chat_id": gid,
                "plan_code": pay["plan_code"],
                "status": "active",
                "started_at": cur_sub.get("started_at") or now.isoformat(),
                "expires_at": new_exp.isoformat(),
                "grace_until": (new_exp + timedelta(days=GRACE_PERIOD_DAYS)).isoformat(),
                "claimed_by_user_id": cur_sub.get("claimed_by_user_id") or pay["payer_user_id"],
                "trial_used": True,
                "usage_deals_month": int(cur_sub.get("usage_deals_month") or 0),
                "usage_ai_month": int(cur_sub.get("usage_ai_month") or 0),
                "usage_month_key": _month_key(now),
                "updated_at": now.isoformat(),
            }
            self._subscriptions[gid] = sub
            self._sb_upsert("group_subscriptions", sub, on_conflict="group_chat_id")

        await self._audit(platform_owner_id, "platform_owner", f"group_plan_payment_{pay['status']}", gid, {"payment_id": pid, "note": note})

        if self.notifier is not None:
            msg_txt = (
                f"✅ আপনার গ্রুপের {pay['plan_code'].upper()} প্ল্যান পেমেন্ট ({pid}) অনুমোদিত হয়েছে! মেয়াদ: {sub['expires_at'][:10]} পর্যন্ত।"
                if approve and sub
                else f"❌ আপনার প্ল্যান পেমেন্ট ({pid}) বাতিল হয়েছে। কারণ: {note or 'TrxID মেলেনি'}।"
            )
            await self.notifier.notify_admins(
                group_chat_id=gid,
                group_title=f"Group {gid}",
                event_type=f"plan_payment_{pay['status']}",
                target_admin_ids=[int(pay["payer_user_id"])],
                message_text=msg_txt,
            )
        return {"payment": pay, "subscription": sub}

    def check_group_plan_status(self, group_chat_id: int, *, now_dt: datetime | None = None) -> dict[str, Any]:
        """Evaluate current plan, expiry, grace window, and whether new escrow deals are allowed."""
        gid = int(group_chat_id)
        now = now_dt or _now_utc()
        sub = self._subscriptions.get(gid)
        if sub is None:
            return {
                "status": "unsubscribed",
                "plan_code": None,
                "can_create_deals": True,  # legacy groups until claimed
                "in_grace": False,
                "expired": False,
                "limits": self._plans["trial"],
            }
        plan = self._plans.get(sub["plan_code"]) or self._plans["trial"]
        exp = _parse_iso(sub.get("expires_at"))
        grace = _parse_iso(sub.get("grace_until")) or (exp + timedelta(days=GRACE_PERIOD_DAYS) if exp else None)

        if sub.get("status") == "suspended":
            return {
                "status": "suspended",
                "plan_code": sub["plan_code"],
                "can_create_deals": False,
                "in_grace": False,
                "expired": True,
                "pause_notice_bn": "⏸️ এই গ্রুপের NexaPilot প্ল্যান সাময়িকভাবে স্থগিত আছে। ওনার প্যানেল থেকে চালু করতে পারবেন।",
                "limits": plan,
            }

        if exp and now > exp:
            if grace and now <= grace:
                return {
                    "status": "grace",
                    "plan_code": sub["plan_code"],
                    "can_create_deals": True,
                    "in_grace": True,
                    "expired": False,
                    "expires_at": sub.get("expires_at"),
                    "grace_until": grace.isoformat(),
                    "warning_bn": "⚠️ আপনার গ্রুপ প্ল্যানের মেয়াদ শেষ হয়েছে (Grace Period চলছে)। নতুন ডিল চালু রাখতে দ্রুত রিনিউ করুন।",
                    "limits": plan,
                }
            return {
                "status": "expired",
                "plan_code": sub["plan_code"],
                "can_create_deals": False,
                "in_grace": False,
                "expired": True,
                "expires_at": sub.get("expires_at"),
                "pause_notice_bn": "⏸️ এই গ্রুপের NexaPilot প্ল্যানের মেয়াদ শেষ হওয়ায় নতুন Escrow ডিল সাময়িকভাবে বন্ধ আছে। পুরনো হিসাব দেখা যাবে; ওনার প্যানেল থেকে রিনিউ করতে পারবেন।",
                "limits": plan,
            }

        deals_used = int(sub.get("usage_deals_month") or 0)
        deals_limit = int(plan.get("monthly_deal_limit") or 30)
        return {
            "status": sub.get("status", "active"),
            "plan_code": sub["plan_code"],
            "can_create_deals": deals_used < deals_limit,
            "in_grace": False,
            "expired": False,
            "expires_at": sub.get("expires_at"),
            "usage_deals_month": deals_used,
            "monthly_deal_limit": deals_limit,
            "usage_ai_month": int(sub.get("usage_ai_month") or 0),
            "monthly_ai_limit": int(plan.get("monthly_ai_limit") or 200),
            "limits": plan,
        }

    # ------------------------------------------------------------------
    # 5. Per-Group Authorization & Managed Groups List
    # ------------------------------------------------------------------

    async def _ensure_group_admins_synced(self, gid: int) -> dict[str, Any]:
        """Ensure a discovered group has synced Telegram owner/admins when group_agent is attached."""
        prof = await self.store.get_group_agent_profile(gid) or {}
        if not prof.get("telegram_admins") and self.group_agent is not None:
            try:
                synced = await self.group_agent.sync_group_admins(
                    gid,
                    force=True,
                    group_title=str(prof.get("group_title") or ""),
                    group_username=prof.get("group_username"),
                )
                if synced:
                    return synced
            except Exception as exc:
                logger.debug("Auto-sync admins skipped for group %s: %s", gid, exc)
        return prof

    async def authorize_group_panel(
        self, group_chat_id: int, user_id: int, *, required_perm: str | None = None
    ) -> dict[str, Any]:
        """
        Strict server-side per-group authorization check:
        - Role is ALWAYS computed per group from synced Telegram Owner/Admins:
          * Telegram Group Creator/Owner (`telegram_owner_id`) -> `role='owner'` (Owner / Master, full access).
          * Verified Telegram Group Admin -> `role='admin'` (admin-scoped by `group_panel_permissions`),
            NEVER falsely labelled `owner` even if the user is a platform admin!
          * Ordinary member -> DENIED (`EscrowPermissionError`)!
        - Platform Owner fallback applies ONLY when Telegram owner has not been synced yet.
        """
        gid = int(group_chat_id)
        uid = int(user_id)
        prof = await self._ensure_group_admins_synced(gid)

        tg_owner_id = prof.get("telegram_owner_id")
        tg_admins = list(prof.get("telegram_admins") or [])
        has_synced_owner = tg_owner_id is not None or any(a.get("is_owner") for a in tg_admins)

        is_group_owner = tg_owner_id is not None and int(tg_owner_id) == uid
        if not is_group_owner:
            for a in tg_admins:
                if a.get("is_owner") and int(a.get("user_id") or 0) == uid:
                    is_group_owner = True
                    break

        # Only fall back to platform owner when Telegram owner has NOT been synced for this group yet
        if not is_group_owner and not has_synced_owner and self.esc.is_owner(uid):
            is_group_owner = True

        if is_group_owner:
            return {
                "authorized": True,
                "role": "owner",
                "permissions": {
                    "can_view_accounting": True,
                    "can_manage_deals": True,
                    "can_manage_rules": True,
                    "can_manage_moderation": True,
                    "can_manage_settings": True,
                    "can_manage_admins": True,
                },
            }

        # Check Telegram Admin status + explicit panel permissions
        is_tg_admin = any(int(a.get("user_id") or 0) == uid for a in tg_admins)
        if not is_tg_admin:
            raise EscrowPermissionError("🚫 শুধুমাত্র এই গ্রুপের Owner বা ভেরিফাইড Admin-রাই কন্ট্রোল প্যানেল দেখতে পারবেন।")

        perm_rec = self._panel_perms.get((gid, uid)) or {
            "can_view_accounting": True,
            "can_manage_deals": True,
            "can_manage_rules": False,
            "can_manage_moderation": True,
            "can_manage_settings": False,
            "can_manage_admins": False,
        }
        if required_perm and not perm_rec.get(required_perm, False):
            raise EscrowPermissionError(f"🚫 এই সেকশনের ({required_perm}) অনুমতি শুধুমাত্র গ্রুপ Owner (Master)-এর।")
        return {"authorized": True, "role": "admin", "permissions": perm_rec}

    async def set_admin_panel_permissions(
        self,
        *,
        group_chat_id: int,
        owner_user_id: int,
        target_admin_id: int,
        permissions: dict[str, bool],
    ) -> dict[str, Any]:
        """Only Group Owner (Master) can grant/revoke panel permissions for group admins."""
        gid = int(group_chat_id)
        auth = await self.authorize_group_panel(gid, owner_user_id, required_perm="can_manage_admins")
        if auth["role"] != "owner":
            raise EscrowPermissionError("শুধুমাত্র গ্রুপ ওনার (Master) অ্যাডমিন পারমিশন পরিবর্তন করতে পারবেন।")
        rec = self._set_panel_perm(
            gid,
            target_admin_id,
            role="admin",
            can_view_accounting=bool(permissions.get("can_view_accounting", True)),
            can_manage_deals=bool(permissions.get("can_manage_deals", True)),
            can_manage_rules=bool(permissions.get("can_manage_rules", False)),
            can_manage_moderation=bool(permissions.get("can_manage_moderation", True)),
            can_manage_settings=bool(permissions.get("can_manage_settings", False)),
            can_manage_admins=False,  # Only Owner/Master manages admins!
            granted_by=owner_user_id,
        )
        await self._audit(owner_user_id, "owner", "panel_permissions_updated", gid, {"target_admin_id": target_admin_id})
        return rec

    async def _discover_known_group_ids(self) -> set[int]:
        """Discover all existing groups where NexaPilot has presence (profiles, settings, deals, onboarding, memory)."""
        candidate_gids: set[int] = set(self._onboarding.keys()) | set(self._subscriptions.keys())
        if hasattr(self.store, "group_agent_profiles"):
            candidate_gids |= set(getattr(self.store, "group_agent_profiles").keys())
        if hasattr(self.store, "group_settings"):
            candidate_gids |= set(getattr(self.store, "group_settings").keys())
        if self._has_supabase():
            for tbl in ("group_agent_profiles", "group_settings", "group_onboarding_states", "group_subscriptions"):
                for r in self._sb_select_all(tbl):
                    if r.get("group_chat_id") is not None and int(r["group_chat_id"]) < 0:
                        candidate_gids.add(int(r["group_chat_id"]))
        # Also discover from recent escrow deals (e.g. existing @tedtbuysell deals!)
        try:
            for d in await self.store.list_deals(limit=200):
                dgid = d.get("group_chat_id")
                if dgid is not None and int(dgid) < 0:
                    candidate_gids.add(int(dgid))
        except Exception:
            pass
        if self.group_agent is not None:
            candidate_gids |= set(getattr(self.group_agent, "_admin_sync_ts", {}).keys())
        return {g for g in candidate_gids if int(g) < 0}

    async def list_user_managed_groups(self, user_id: int) -> list[dict[str, Any]]:
        """Return ONLY groups where `user_id` is Owner/Master or verified Telegram Admin (auto-syncing existing groups!)."""
        uid = int(user_id)
        candidate_gids = await self._discover_known_group_ids()

        managed: list[dict[str, Any]] = []
        today_prefix = _now_utc().strftime("%Y-%m-%d")
        for gid in sorted(candidate_gids):
            try:
                auth = await self.authorize_group_panel(gid, uid)
            except EscrowPermissionError:
                continue
            prof = await self.store.get_group_agent_profile(gid) or {}
            plan_st = self.check_group_plan_status(gid)
            ob = self._onboarding.get(gid) or {}
            owner_entry = next(
                (a for a in (prof.get("telegram_admins") or []) if a.get("is_owner") or int(a.get("user_id") or 0) == int(prof.get("telegram_owner_id") or -1)),
                None,
            )
            owner_label = (
                format_user_mention(owner_entry.get("user_id"), owner_entry.get("username"), owner_entry.get("display_name"))
                if owner_entry
                else None
            )
            deals = [d for d in await self.store.list_deals(limit=200) if int(d.get("group_chat_id") or 0) == gid]
            active_deals = [d for d in deals if d.get("status") not in ("released", "cancelled", "refunded")]
            today_fee = sum(
                float(d.get("fee_amount") or 0)
                for d in deals
                if d.get("status") == "released" and str(d.get("updated_at") or d.get("created_at") or "").startswith(today_prefix)
            )
            is_claimed = gid in self._subscriptions or gid in self._onboarding
            managed.append(
                {
                    "group_chat_id": gid,
                    "group_title": prof.get("group_title") or ob.get("group_title") or f"Group {gid}",
                    "group_username": prof.get("group_username") or ob.get("group_username"),
                    "role": auth["role"],
                    "role_label_bn": "Owner (Master)" if auth["role"] == "owner" else "Admin",
                    "owner_label": owner_label,
                    "plan_code": plan_st.get("plan_code") or "trial",
                    "plan_status": plan_st.get("status") or ("unclaimed" if not is_claimed else "active"),
                    "expires_at": plan_st.get("expires_at"),
                    "onboarding_status": ob.get("status", "unclaimed" if not is_claimed else "active"),
                    "needs_claim": not is_claimed,
                    "active_deals_count": len(active_deals),
                    "today_fee_bdt": round(today_fee, 2),
                    "bot_permissions_ok": bool(ob.get("bot_permissions_ok", True)),
                }
            )
        return managed

    # ------------------------------------------------------------------
    # 6. Per-Group Accounting (Deterministic Ledger + CSV Export) & All 11 Panel Sections
    # ------------------------------------------------------------------

    async def get_group_accounting(self, group_chat_id: int, actor_user_id: int) -> dict[str, Any]:
        """Exact deterministic accounting strictly scoped to THIS group."""
        gid = int(group_chat_id)
        await self.authorize_group_panel(gid, actor_user_id, required_perm="can_view_accounting")
        deals = [d for d in await self.store.list_deals(limit=500) if int(d.get("group_chat_id") or 0) == gid]

        total_held = 0.0
        total_released = 0.0
        total_fee = 0.0
        total_admin_share = 0.0
        total_owner_share = 0.0
        dispute_holds = 0.0
        per_admin: dict[int, dict[str, Any]] = {}

        for d in deals:
            st = str(d.get("status") or "")
            amt = float(d.get("amount") or 0)
            fee = float(d.get("fee_amount") or 0)
            aid = d.get("assigned_admin_id")
            if aid is not None:
                aid_i = int(aid)
                entry = per_admin.setdefault(
                    aid_i,
                    {"admin_id": aid_i, "held_bdt": 0.0, "released_bdt": 0.0, "fee_collected_bdt": 0.0, "deals_count": 0},
                )
                entry["deals_count"] += 1
            else:
                entry = None

            if st in ("payment_verified", "delivered"):
                total_held += amt
                if entry:
                    entry["held_bdt"] += amt
            elif st == "disputed":
                dispute_holds += amt
                if entry:
                    entry["held_bdt"] += amt
            elif st == "released":
                total_released += amt
                total_fee += fee
                adm_share = float(d.get("admin_fee_share") or round(fee * 0.5, 2))
                own_share = float(d.get("owner_fee_share") or round(fee - adm_share, 2))
                total_admin_share += adm_share
                total_owner_share += own_share
                if entry:
                    entry["released_bdt"] += amt
                    entry["fee_collected_bdt"] += fee

        return {
            "group_chat_id": gid,
            "total_deals": len(deals),
            "completed_deals": sum(1 for d in deals if d.get("status") == "released"),
            "disputed_deals": sum(1 for d in deals if d.get("status") == "disputed"),
            "held_amount_bdt": round(total_held, 2),
            "released_amount_bdt": round(total_released, 2),
            "dispute_hold_bdt": round(dispute_holds, 2),
            "total_fee_bdt": round(total_fee, 2),
            "admin_fee_share_bdt": round(total_admin_share, 2),
            "owner_fee_share_bdt": round(total_owner_share, 2),
            "per_admin": list(per_admin.values()),
        }

    async def export_group_accounting_csv(self, group_chat_id: int, actor_user_id: int) -> str:
        """Deterministic CSV export of THIS group's deals & accounting (no full wallets/secrets!)."""
        gid = int(group_chat_id)
        await self.authorize_group_panel(gid, actor_user_id, required_perm="can_view_accounting")
        deals = [d for d in await self.store.list_deals(limit=500) if int(d.get("group_chat_id") or 0) == gid]
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["deal_id", "status", "item", "amount_bdt", "fee_bdt", "fee_payer", "assigned_admin_id", "trx_id_masked", "created_at"])
        for d in deals:
            trx = str(d.get("trx_id") or "")
            masked_trx = ("***" + trx[-4:]) if len(trx) > 4 else trx
            writer.writerow(
                [
                    d.get("deal_id") or d.get("id"),
                    d.get("status"),
                    str(d.get("item_description") or "")[:80],
                    d.get("amount"),
                    d.get("fee_amount"),
                    d.get("fee_payer"),
                    d.get("assigned_admin_id") or "",
                    masked_trx,
                    d.get("created_at") or "",
                ]
            )
        return buf.getvalue()

    async def get_group_panel_section(
        self, group_chat_id: int, actor_user_id: int, section: str = "dashboard"
    ) -> dict[str, Any]:
        """Unified loader for all 11 Per-Group Control Panel sections."""
        gid = int(group_chat_id)
        perm_map = {
            "accounting": "can_view_accounting",
            "deals": "can_manage_deals",
            "moderation": "can_manage_moderation",
            "rules_agent": "can_manage_rules",
            "settings": "can_manage_settings",
        }
        auth = await self.authorize_group_panel(gid, actor_user_id, required_perm=perm_map.get(section))
        prof = await self.store.get_group_agent_profile(gid) or {"group_chat_id": gid, "group_title": f"Group {gid}"}
        plan_st = self.check_group_plan_status(gid)
        ob = self._onboarding.get(gid) or {"status": "active", "bot_permissions_ok": True, "missing_permissions": []}
        deals = [d for d in await self.store.list_deals(limit=200) if int(d.get("group_chat_id") or 0) == gid]

        if section == "dashboard":
            acct = await self.get_group_accounting(gid, actor_user_id)
            escrow_admins = await self.store.list_escrow_admins(only_active=True)
            return {
                "section": "dashboard",
                "group_chat_id": gid,
                "group_title": prof.get("group_title"),
                "role": auth["role"],
                "permissions": auth["permissions"],
                "plan": plan_st,
                "onboarding": ob,
                "kpis": {
                    **acct,
                    "active_deals": sum(1 for d in deals if d.get("status") not in ("released", "cancelled", "refunded")),
                    "pending_payments": sum(1 for d in deals if d.get("status") == "payment_submitted"),
                    "telegram_admins_count": len(prof.get("telegram_admins") or []),
                    "escrow_admins_online": sum(1 for a in escrow_admins if a.get("status") == "online"),
                },
                "recent_deals": deals[:10],
            }

        if section == "deals":
            safe_deals = []
            for d in deals:
                trx = str(d.get("trx_id") or "")
                safe_deals.append({**d, "trx_id_masked": ("***" + trx[-4:]) if len(trx) > 4 else trx})
            return {"section": "deals", "group_chat_id": gid, "deals": safe_deals}

        if section == "accounting":
            return {"section": "accounting", **(await self.get_group_accounting(gid, actor_user_id))}

        if section == "admins":
            esc_admins = await self.store.list_escrow_admins(only_active=False)
            masked_esc = [
                {
                    **a,
                    "bkash_number": mask_bd_wallet(a.get("bkash_number")),
                    "nagad_number": mask_bd_wallet(a.get("nagad_number")),
                }
                for a in esc_admins
            ]
            return {
                "section": "admins",
                "group_chat_id": gid,
                "can_manage_admins": auth["role"] == "owner",
                "telegram_owner_id": prof.get("telegram_owner_id"),
                "telegram_admins": prof.get("telegram_admins") or [],
                "escrow_admins": masked_esc,
            }

        if section == "rules_agent":
            versions = await self.store.list_group_rule_versions(gid, limit=15)
            structured = prof.get("structured_rules") or {}
            return {
                "section": "rules_agent",
                "group_chat_id": gid,
                "group_title": prof.get("group_title"),
                "language_pref": prof.get("language_pref", "auto"),
                "tone": prof.get("tone", "warm_smart"),
                "welcome_text": prof.get("welcome_text") or "",
                "rules_text": prof.get("rules_text") or "",
                "custom_rules": structured.get("custom_rules") or [],
                "rules_version": prof.get("rules_version", 1),
                "version_history": versions,
                "knowledge_faq": prof.get("knowledge_faq") or [],
            }

        if section == "watchlist":
            structured = prof.get("structured_rules") or {}
            return {"section": "watchlist", "group_chat_id": gid, "watchlists": structured.get("watchlists") or []}

        if section == "billing":
            pays = [p for p in self._billing_payments.values() if int(p["group_chat_id"]) == gid]
            return {
                "section": "billing",
                "group_chat_id": gid,
                "plan_status": plan_st,
                "plans": await self.list_plans(),
                "payments": pays,
            }

        if section == "settings":
            gs = await self.mod.get_group_settings(gid)
            structured = prof.get("structured_rules") or {}
            return {
                "section": "settings",
                "group_chat_id": gid,
                "group_settings": gs,
                "inbox_deal_policy": structured.get("inbox_deal_policy", "prohibited"),
                "fee_policy_note": structured.get("fee_policy_note", ""),
                "onboarding_status": ob.get("status", "active"),
            }

        if section in ("members", "moderation", "audit"):
            audits = list(getattr(self.store, "audit_logs", []))
            grp_audits = [a for a in audits if str(a.get("entity_id") or "") == str(gid)][-40:]
            return {"section": section, "group_chat_id": gid, "logs": grp_audits}

        raise EscrowValidationError(f"Unknown panel section '{section}'.")

    async def update_group_settings(
        self, *, group_chat_id: int, actor_user_id: int, updates: dict[str, Any]
    ) -> dict[str, Any]:
        gid = int(group_chat_id)
        auth = await self.authorize_group_panel(gid, actor_user_id, required_perm="can_manage_settings")
        prof = await self.store.get_group_agent_profile(gid) or {"group_chat_id": gid}
        structured = dict(prof.get("structured_rules") or {})

        prof_patch: dict[str, Any] = {}
        if "inbox_deal_policy" in updates:
            structured["inbox_deal_policy"] = str(updates["inbox_deal_policy"])
        if "fee_policy_note" in updates:
            structured["fee_policy_note"] = sanitize_user_reply(str(updates["fee_policy_note"]))
        if "language_pref" in updates:
            prof_patch["language_pref"] = str(updates["language_pref"])
        if "tone" in updates:
            prof_patch["tone"] = str(updates["tone"])
        if "welcome_text" in updates:
            prof_patch["welcome_text"] = sanitize_user_reply(str(updates["welcome_text"]))
        if "rules_text" in updates:
            prof_patch["rules_text"] = sanitize_user_reply(str(updates["rules_text"]))
            prof_patch["rules_version"] = int(prof.get("rules_version") or 1) + 1
        prof_patch["structured_rules"] = structured
        updated = await self.store.upsert_group_agent_profile(gid, prof_patch)

        if "paused" in updates and auth["role"] == "owner":
            ob = dict(self._onboarding.get(gid) or {"group_chat_id": gid})
            ob["status"] = "paused" if updates["paused"] else "active"
            self._onboarding[gid] = ob
            self._sb_upsert("group_onboarding_states", ob, on_conflict="group_chat_id")

        await self._audit(actor_user_id, auth["role"], "group_panel_settings_updated", gid, {"keys": list(updates.keys())})
        return {"ok": True, "profile": updated}

    async def get_platform_overview(self, platform_owner_id: int) -> dict[str, Any]:
        """Platform Owner view: all groups, plans, pending payments, revenue, expiry."""
        if not self.esc.is_owner(platform_owner_id):
            raise EscrowPermissionError("শুধুমাত্র প্ল্যাটফর্ম ওনার এই প্যানেল দেখতে পারবেন।")
        pending_pays = [p for p in self._billing_payments.values() if p["status"] == "pending"]
        approved_rev = sum(float(p["amount_bdt"]) for p in self._billing_payments.values() if p["status"] == "approved")
        return {
            "total_groups": len(set(self._onboarding.keys()) | set(self._subscriptions.keys())),
            "subscriptions": list(self._subscriptions.values()),
            "pending_payments": pending_pays,
            "total_subscription_revenue_bdt": round(approved_rev, 2),
            "plans": await self.list_plans(only_active=False),
        }

    async def _audit(
        self, actor_id: int, actor_role: str, action: str, entity_id: Any, details: dict[str, Any]
    ) -> None:
        try:
            await self.store.create_audit_log(
                {
                    "actor_user_id": int(actor_id),
                    "actor_role": actor_role,
                    "action": action,
                    "entity_type": "group_panel",
                    "entity_id": str(entity_id),
                    "details": details,
                }
            )
        except Exception:
            pass
