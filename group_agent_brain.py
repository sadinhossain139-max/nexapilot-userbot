from __future__ import annotations

import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from escrow_ai_coordinator import is_anonymous_admin_actor
from escrow_service import (
    DEFAULT_FEE_PERCENT,
    FLAT_FEE_AMOUNT_BDT,
    FLAT_FEE_THRESHOLD_BDT,
    EscrowService,
    calculate_escrow_fee,
)
from group_moderation import GroupModerationService

logger = logging.getLogger("nexapilot.group_agent")

_BN_SCRIPT_RE = re.compile(r"[\u0980-\u09FF]")
_BN_DIGIT_MAP = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

_BANGLISH_CUE_RE = re.compile(
    r"\b(?:kivabe|koto|korbo|korle|korte|koren|kore|tumi|tomar|ami|amra|apni|ei|eta|ekhan|ekhane|"
    r"holo|hobe|na|nishedh|bolba|bolo|mone\s+rakho|sudhu|onno|bhai|bro|taka|takay|takar|tk|dam|"
    r"dorkar|lagbe|pathaisi|pathai|kemon|aso|achen|parba|paro|ki\s+ki|gula|por|rat|din|diba|dite)\b",
    re.IGNORECASE,
)

_AGENT_NAME_RE = re.compile(
    r"(?:^|[\s,।!?])(?:nexa|nexapilot|agent|নেক্সা|নেক্সাপাইলট|এজেন্ট)(?:$|[\s,।!?:;])",
    re.IGNORECASE,
)

# Proactive question cues (ONLY when clearly asking about group rules / fee / escrow how-to)
_QUESTION_CUE_RE = re.compile(
    r"(?:\?|\b(?:kivabe|koto|ki|what|how|can\s+i|where|when|rules?|fee|charge|commission)\b|কিভাবে|কত|কী|কি|নিয়ম|ফি)",
    re.IGNORECASE,
)
_GROUP_HELP_TOPIC_RE = re.compile(
    r"(?:\b(?:deal|escrow|fee|charge|commission|rules?|rule|inbox\s+deal|scam\s+check|admin\s+list)\b|"
    r"ডিল|এসক্রো|ফি|নিয়ম|রুলস|ইনবক্স)",
    re.IGNORECASE,
)

# Rule teaching / update intent (when addressed to agent)
_RULE_CHANGE_RE = re.compile(
    r"(?:\b(?:rule\s+holo|rules?\s+holo|set\s+rule|add\s+rule|new\s+rule|change\s+rule|update\s+rule|"
    r"mone\s+rakho|ekhan\s+theke|add\s+faq|set\s+faq|sudhu\s+.+?\s+sell\s+hobe|allow\s+na|bolba)\b|"
    r"নিয়ম\s*হলো|নিয়ম\s*হল|মনে\s*রাখো|মনে\s*রাখবে|এখন\s*থেকে|নতুন\s*নিয়ম|শুধু\s+.+?\s+বিক্রি\s*হবে)",
    re.IGNORECASE,
)
_RULE_VIEW_RE = re.compile(
    r"(?:\b(?:rules?\s+(?:gula\s+)?bolo|group\s+er\s+rules?|show\s+rules?|what\s+are\s+the\s+rules?|rules\s+ki)\b|"
    r"নিয়ম(?:গুলো|াবলি)?\s*(?:বলো|বলুন|দেখাও|কি))",
    re.IGNORECASE,
)
_FEE_QUESTION_RE = re.compile(
    r"(?:\b(?:fee|charge|commission)\b|ফি|চার্জ|কমিশন)",
    re.IGNORECASE,
)
_FEE_AMOUNT_RE = re.compile(
    r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:৳|tk\.?|taka|takar|takay|bdt|টাকা|টাকার|টাকায়)?",
    re.IGNORECASE,
)
_APPROVE_PAYMENT_ASK_RE = re.compile(
    r"(?:\b(?:approve|confirm|verify)\b.*?(?:\b(?:payment|pay|ck|check|taka|deal)\b|পেমেন্ট|টাকা)|"
    r"(?:\b(?:payment|ck|pathaisi|paid)\b|পেমেন্ট|পাঠাইছি).*?(?:\b(?:approve|kore\s*dite|kore\s*dao)\b|অ্যাপ্রুভ))",
    re.IGNORECASE,
)
_IDENTITY_ASK_RE = re.compile(
    r"(?:\b(?:tumi\s+ke|who\s+are\s+you|what\s+can\s+you\s+do|ki\s+ki\s+korte\s+paro|introduce\s+yourself)\b|"
    r"তুমি\s*কে|আপনি\s*কে|কী\s*কী\s*করতে\s*পার)",
    re.IGNORECASE,
)
_INBOX_QUESTION_RE = re.compile(
    r"(?:\b(?:inbox|dm)\b|ইনবক্স|ডিএম)",
    re.IGNORECASE,
)


def detect_user_language(text: str) -> str:
    """Detect user's language: 'bn' (Bengali script), 'banglish' (Romanized Bangla), or 'en' (English)."""
    s = str(text or "").strip()
    if _BN_SCRIPT_RE.search(s):
        return "bn"
    if _BANGLISH_CUE_RE.search(s):
        return "banglish"
    return "en"


def _strip_agent_addressing(text: str, bot_username: str = "") -> str:
    s = str(text or "").strip()
    if bot_username:
        s = re.sub(rf"@{re.escape(bot_username.lstrip('@'))}\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"^\s*(?:nexa|nexapilot|agent|নেক্সা|নেক্সাপাইলট|এজেন্ট)[,।:;\-\s]*", "", s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip()


def _format_money(val: float) -> str:
    return f"{val:.0f}" if float(val).is_integer() else f"{val:.2f}"


@dataclass
class GroupAgentMessage:
    group_chat_id: int
    group_title: str = ""
    group_username: str | None = None
    sender_id: int | None = None
    sender_username: str | None = None
    sender_display_name: str | None = None
    sender_chat_id: int | None = None
    is_telegram_group_admin: bool = False
    text: str = ""
    reply_to_is_bot: bool = False
    recent_messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class AgentTrigger:
    should_respond: bool
    addressed: bool
    proactive: bool
    reason_code: str


class PerGroupSmartAgent:
    """
    NexaPilot Per-Group Smart Agent Brain:
    - Anyone in the group can ask anything in Bangla, Banglish, or English (language-matched replies).
    - Every group has its own isolated profile, rules, FAQ knowledge, version history, and bounded memory.
    - Verified Owner/Admins (non-anonymous) can teach/update rules in natural language.
    - Routes addressed & contextual requests through Groq (AIProxyPool) with deterministic exact-number guardrails
      and graceful stored-data/apology fallback when Groq is unavailable.
    - NEVER auto-approves payments, NEVER leaks cross-group rules, NEVER leaks secrets/PINs/OTPs/full wallets.
    """

    def __init__(
        self,
        *,
        escrow_service: EscrowService,
        moderation_service: GroupModerationService,
        proxy_pool: Any = None,
        bot_username: str = "NexaPilotAppBot",
        user_cooldown_sec: float = 2.5,
        group_max_per_minute: int = 12,
        cache_ttl_sec: float = 60.0,
    ) -> None:
        self.esc = escrow_service
        self.mod = moderation_service
        self.proxy_pool = proxy_pool
        self.bot_username = str(bot_username or "NexaPilotAppBot").lstrip("@")
        self.user_cooldown_sec = float(user_cooldown_sec)
        self.group_max_per_minute = max(1, int(group_max_per_minute))
        self.cache_ttl_sec = float(cache_ttl_sec)

        # Strictly group-scoped in-memory rate limits, active follow-up windows, and read-only FAQ cache
        self._user_last_ts: dict[tuple[int, int], float] = {}
        self._group_window: dict[int, deque[float]] = {}
        self._active_convo: dict[tuple[int, int], float] = {}
        self._faq_cache: dict[tuple[int, int, str], tuple[float, str]] = {}

    async def get_or_init_profile(
        self, group_chat_id: int, *, group_title: str = "", group_username: str | None = None
    ) -> dict[str, Any]:
        """Load THIS group's isolated agent profile (strictly keyed by group_chat_id)."""
        gid = int(group_chat_id)
        prof = await self.esc.store.get_group_agent_profile(gid)
        if prof is not None:
            return prof
        # Seed from existing group_settings if present
        gs = await self.mod.get_group_settings(gid)
        return {
            "group_chat_id": gid,
            "group_title": group_title or f"Group {gid}",
            "group_username": group_username,
            "purpose": "buy_sell",
            "language_pref": "auto",
            "tone": "warm_smart",
            "welcome_text": gs.get("welcome_text"),
            "rules_text": gs.get("rules_text"),
            "structured_rules": {
                "inbox_deal_policy": "prohibited",
                "escrow_enabled": True,
                "fee_policy_note": f"<= {int(FLAT_FEE_THRESHOLD_BDT)} BDT: flat {int(FLAT_FEE_AMOUNT_BDT)} BDT; > {int(FLAT_FEE_THRESHOLD_BDT)} BDT: {int(DEFAULT_FEE_PERCENT)}%",
                "custom_rules": [],
            },
            "knowledge_faq": [],
            "rules_version": 1,
            "updated_by": None,
        }

    def check_trigger(self, msg: GroupAgentMessage, *, now_ts: float | None = None) -> AgentTrigger:
        """Decide whether the smart agent should respond (addressed vs contextual proactive help vs silent)."""
        raw = str(msg.text or "").strip()
        if not raw or raw.startswith("/"):
            return AgentTrigger(False, False, False, "empty_or_command")

        ts = now_ts if now_ts is not None else time.monotonic()
        low = raw.lower()
        bot_mention = f"@{self.bot_username.lower()}" in low if self.bot_username else False
        named = bool(_AGENT_NAME_RE.search(raw))

        if bot_mention or msg.reply_to_is_bot or named:
            return AgentTrigger(True, True, False, "directly_addressed")

        # Follow-up in an active conversation with the bot (within 90s)
        if msg.sender_id is not None:
            last_convo = self._active_convo.get((int(msg.group_chat_id), int(msg.sender_id)))
            if last_convo is not None and (ts - last_convo) <= 90.0 and _QUESTION_CUE_RE.search(raw):
                return AgentTrigger(True, True, False, "active_convo_followup")

        # Proactive contextual help ONLY for genuine group/escrow/fee/rule questions (NEVER ordinary chatter!)
        if _QUESTION_CUE_RE.search(raw) and _GROUP_HELP_TOPIC_RE.search(raw):
            return AgentTrigger(True, False, True, "proactive_group_help")

        return AgentTrigger(False, False, False, "unaddressed_chatter_ignored")

    def _check_rate_limit(self, group_chat_id: int, sender_id: int | None, now_ts: float) -> bool:
        """Return True if rate-limited (prevents spam loops & respects proxy limits)."""
        gid = int(group_chat_id)
        if sender_id is not None:
            ukey = (gid, int(sender_id))
            last_u = self._user_last_ts.get(ukey)
            if last_u is not None and (now_ts - last_u) < self.user_cooldown_sec:
                return True
        win = self._group_window.setdefault(gid, deque(maxlen=60))
        while win and (now_ts - win[0]) > 60.0:
            win.popleft()
        if len(win) >= self.group_max_per_minute:
            return True
        if sender_id is not None:
            self._user_last_ts[(gid, int(sender_id))] = now_ts
        win.append(now_ts)
        return False

    async def _is_verified_group_manager(self, msg: GroupAgentMessage) -> tuple[bool, str]:
        """Verify non-anonymous Owner, Escrow Admin, or Telegram Group Admin."""
        if msg.sender_id is None:
            return False, "anonymous"
        uid = int(msg.sender_id)
        if self.esc.is_owner(uid):
            return True, "owner"
        if await self.mod.is_admin_or_owner(uid):
            return True, "admin"
        if msg.is_telegram_group_admin:
            return True, "group_admin"
        return False, "member"

    def _invalidate_group_cache(self, group_chat_id: int) -> None:
        gid = int(group_chat_id)
        for k in [key for key in self._faq_cache if key[0] == gid]:
            self._faq_cache.pop(k, None)

    async def _apply_natural_rule_change(
        self,
        *,
        msg: GroupAgentMessage,
        profile: dict[str, Any],
        lang: str,
    ) -> dict[str, Any]:
        """Allow ONLY verified non-anonymous Owner/Admin to teach/change this group's rules in natural language."""
        gid = int(msg.group_chat_id)

        # 1. Anonymous admin strictly blocked from changing rules!
        if is_anonymous_admin_actor(
            user_id=msg.sender_id,
            sender_chat_id=msg.sender_chat_id,
            chat_id=gid,
            username=msg.sender_username,
        ):
            await self._audit(
                0,
                "anonymous_admin",
                "anonymous_admin_rule_change_blocked",
                gid,
                {"reason_code": "anonymous_admin_blocked"},
            )
            return {
                "handled": True,
                "route": "rule_change_blocked_anonymous",
                "reason_code": "anonymous_admin_blocked",
                "anonymous_blocked": True,
                "lang": "bn",
                "reply_text": (
                    "⚠️ Anonymous Admin হিসেবে গ্রুপের নিয়ম বা সেটিংস পরিবর্তন করা যাবে না।\n"
                    "নিরাপত্তার জন্য গ্রুপ Admin সেটিংস থেকে 'Remain Anonymous' বন্ধ করে নিজের অ্যাকাউন্ট থেকে বলুন।"
                ),
            }

        # 2. Ordinary member politely refused!
        allowed, role = await self._is_verified_group_manager(msg)
        if not allowed:
            await self._audit(
                int(msg.sender_id or 0),
                "member",
                "member_rule_change_refused",
                gid,
                {"reason_code": "permission_denied"},
            )
            refusals = {
                "bn": "🚫 দুঃখিত, শুধুমাত্র এই গ্রুপের Owner বা ভেরিফাইড Admin-রাই গ্রুপের নিয়ম পরিবর্তন করতে পারবেন।",
                "banglish": "🚫 Sorry, shudhu ei group-er Owner ba verified Admin-rai group-er rules change korte parben.",
                "en": "🚫 Sorry, only this group's Owner or verified Admins can change the group's rules.",
            }
            return {
                "handled": True,
                "route": "rule_change_refused",
                "reason_code": "permission_denied",
                "permission_denied": True,
                "lang": lang,
                "reply_text": refusals[lang],
            }

        # 3. Verified Owner/Admin -> parse natural rule, version it, save isolated to THIS group, audit log!
        clean_rule = _strip_agent_addressing(msg.text, self.bot_username)
        structured = dict(profile.get("structured_rules") or {})
        custom_rules = list(structured.get("custom_rules") or [])
        if clean_rule and clean_rule not in custom_rules:
            custom_rules.append(clean_rule)
        structured["custom_rules"] = custom_rules[-25:]

        low = clean_rule.lower()
        if any(k in low for k in ("inbox", "dm", "ইনবক্স")) and any(
            k in low for k in ("nishedh", "niṣedh", "prohibit", "ban", "not allow", "warning", "নিষেধ", "মানা")
        ):
            structured["inbox_deal_policy"] = "prohibited"
        elif any(k in low for k in ("inbox", "dm", "ইনবক্স")) and any(k in low for k in ("allow", "ok", "অনুমতি")):
            structured["inbox_deal_policy"] = "allowed"

        if any(k in low for k in ("rat ", "night", "am", "pm", "রাত", "টা", "por deal hobe na", "quiet")):
            structured["quiet_hours"] = clean_rule
        if any(k in low for k in ("sudhu", "only", "শুধু", "allow na")):
            structured["allowed_items"] = clean_rule
        if any(k in low for k in ("fee", "ফি", "%", "minimum")):
            structured["fee_policy_note"] = clean_rule

        existing_rules_text = str(profile.get("rules_text") or "").strip()
        new_rules_text = f"{existing_rules_text}\n• {clean_rule}".strip() if existing_rules_text else f"• {clean_rule}"
        new_version = int(profile.get("rules_version") or 1) + 1

        updated = await self.esc.store.upsert_group_agent_profile(
            gid,
            {
                "group_title": msg.group_title or profile.get("group_title"),
                "group_username": msg.group_username or profile.get("group_username"),
                "rules_text": new_rules_text,
                "structured_rules": structured,
                "rules_version": new_version,
                "updated_by": int(msg.sender_id),
            },
        )
        await self.esc.store.create_group_rule_version(
            {
                "group_chat_id": gid,
                "version": new_version,
                "changed_by": int(msg.sender_id),
                "changer_role": role,
                "change_summary": clean_rule[:300],
                "rules_snapshot": {"rules_text": new_rules_text, "structured_rules": structured},
            }
        )
        self._invalidate_group_cache(gid)
        await self._audit(
            int(msg.sender_id),
            role,
            "group_agent_rule_updated",
            gid,
            {"version": new_version, "summary": clean_rule[:200]},
        )

        confirmations = {
            "bn": f"✅ এই গ্রুপের নতুন নিয়ম সেভ হয়েছে (v{new_version}):\n• {clean_rule}\nএখন থেকে সদস্যরা জিজ্ঞেস করলে আমি এই নিয়ম অনুযায়ী উত্তর দেব।",
            "banglish": f"✅ Ei group-er notun rule save hoyeche (v{new_version}):\n• {clean_rule}\nEkhon theke member-ra jiggesh korle ami ei rule onujayi answer dibo.",
            "en": f"✅ Saved new rule for this group (v{new_version}):\n• {clean_rule}\nI will follow and share this rule whenever members ask.",
        }
        return {
            "handled": True,
            "route": "rule_updated",
            "reason_code": "group_agent_rule_updated",
            "rules_version": new_version,
            "profile": updated,
            "lang": lang,
            "reply_text": confirmations[lang],
        }

    def _build_group_rules_fallback(self, profile: dict[str, Any], lang: str) -> str:
        structured = profile.get("structured_rules") or {}
        custom = list(structured.get("custom_rules") or [])
        rules_text = str(profile.get("rules_text") or "").strip()
        inbox_pol = structured.get("inbox_deal_policy", "prohibited")
        fee_note = structured.get(
            "fee_policy_note",
            f"<= {int(FLAT_FEE_THRESHOLD_BDT)} BDT: {int(FLAT_FEE_AMOUNT_BDT)} BDT; > {int(FLAT_FEE_THRESHOLD_BDT)} BDT: {int(DEFAULT_FEE_PERCENT)}%",
        )
        title = profile.get("group_title") or "এই গ্রুপ"

        if lang == "bn":
            lines = [f"📜 {title}-এর নিয়মাবলি (v{profile.get('rules_version', 1)}):"]
            if rules_text:
                lines.append(rules_text)
            elif custom:
                lines.extend(f"• {r}" for r in custom)
            else:
                lines.append("• সব Escrow ডিল ও টাকা-পয়সার কথা শুধুমাত্র এই গ্রুপেই হবে।")
            if inbox_pol == "prohibited":
                lines.append("• ইনবক্স/DM-এ ডিল সম্পূর্ণ নিষেধ — ইনবক্স ডিলে কর্তৃপক্ষ দায়ী থাকবে না।")
            lines.append(f"• Escrow ফি: {fee_note}")
            return "\n".join(lines)

        if lang == "banglish":
            lines = [f"📜 {title}-er rules (v{profile.get('rules_version', 1)}):"]
            if rules_text:
                lines.append(rules_text)
            elif custom:
                lines.extend(f"• {r}" for r in custom)
            else:
                lines.append("• Shob Escrow deal ar takar kotha shudhu ei group-ei hobe.")
            if inbox_pol == "prohibited":
                lines.append("• Inbox/DM-e deal nishedh — inbox deal-e authority dayi thakbe na.")
            lines.append(f"• Escrow fee: {fee_note}")
            return "\n".join(lines)

        lines = [f"📜 Rules for {title} (v{profile.get('rules_version', 1)}):"]
        if rules_text:
            lines.append(rules_text)
        elif custom:
            lines.extend(f"• {r}" for r in custom)
        else:
            lines.append("• All Escrow deals and payment communication must stay inside this group only.")
        if inbox_pol == "prohibited":
            lines.append("• Inbox/DM deals are prohibited — group admins are not responsible for DM deals.")
        lines.append(f"• Escrow fee: {fee_note}")
        return "\n".join(lines)

    async def _ask_groq_brain(
        self,
        *,
        msg: GroupAgentMessage,
        profile: dict[str, Any],
        lang: str,
        exact_facts: dict[str, Any],
        fallback_text: str,
        required_tokens: list[str] | None = None,
    ) -> tuple[str, bool]:
        """
        Route question through server-side Groq AIProxyPool with strict per-group context & exact-number guardrails.
        Returns (reply_text, used_groq). NEVER leaks secrets, PINs, OTPs, full wallets, or other groups' rules.
        """
        if self.proxy_pool is None:
            return fallback_text, False

        lang_instruction = {
            "bn": "Reply in natural, warm, concise Bengali script (বাংলা).",
            "banglish": "Reply in natural, warm, concise Banglish (Romanized Bengali, e.g. 'Ei group e...').",
            "en": "Reply in natural, warm, concise English.",
        }[lang]

        structured = profile.get("structured_rules") or {}
        group_context = {
            "group_title": profile.get("group_title") or msg.group_title or "This Group",
            "purpose": profile.get("purpose") or "buy_sell",
            "rules_version": profile.get("rules_version", 1),
            "rules_text": str(profile.get("rules_text") or "")[:900],
            "structured_rules": structured,
            "knowledge_faq": (profile.get("knowledge_faq") or [])[:10],
        }
        # Bounded recent conversation from THIS group ONLY (no cross-group leakage!)
        recent_snippet = [
            f"{m.get('username') or 'member'}: {str(m.get('text') or '')[:120]}"
            for m in (msg.recent_messages or [])[-5:]
            if m.get("text")
        ]

        sys_prompt = (
            "You are NexaPilot, a smart, warm, helpful AI agent living inside THIS specific Telegram group. "
            f"{lang_instruction} "
            "Follow these strict rules:\n"
            "1. Answer ONLY from THIS group's profile, rules, FAQ, and EXACT_FACTS. Never invent group rules or numbers.\n"
            "2. Keep replies concise (2-5 short lines), friendly, and easy to read.\n"
            "3. Escrow money rules: deals happen in the group ONLY, never DM; payments are NEVER auto-approved from 'ck' or screenshots — a human admin verifies the exact TrxID and taps Approve.\n"
            "4. NEVER ask ordinary users for numeric user IDs, PINs, passwords, or OTPs. NEVER show full wallet numbers.\n"
            "5. Copy every number/amount/fee in EXACT_FACTS verbatim."
        )
        user_prompt = (
            f"GROUP_PROFILE: {group_context}\n"
            f"EXACT_FACTS: {exact_facts}\n"
            f"RECENT_GROUP_CHAT: {recent_snippet}\n"
            f"USER_MESSAGE: {msg.text}"
        )
        try:
            resp = await self.proxy_pool.chat_completion(
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.35,
                max_tokens=260,
            )
            choices = (resp or {}).get("choices") or []
            content = str(((choices[0].get("message") or {}).get("content")) or "").strip() if choices else ""
            if not content:
                return fallback_text, False
            # Exact-number guardrail: reject LLM output if any required system fact/number is missing!
            for tok in (required_tokens or []):
                if tok and str(tok) not in content:
                    logger.warning("[GROUP_AGENT] Guardrail rejected LLM output missing exact token=%s", tok)
                    return fallback_text, False
            return content, True
        except Exception as exc:
            logger.warning("[GROUP_AGENT] Groq brain fallback (group=%s): %s", msg.group_chat_id, exc)
            return fallback_text, False

    async def handle_message(
        self, msg: GroupAgentMessage, *, now_ts: float | None = None
    ) -> dict[str, Any]:
        """
        Main Per-Group Smart Agent entrypoint.
        Handles:
          1. Admin natural-language rule teaching (non-anonymous Owner/Admin only).
          2. Payment-approval attempts via AI (strict no-auto-approve explanation).
          3. Exact system fee queries (with exact-number guardrail).
          4. Group rules / FAQ / inbox policy / identity / general Q&A via Groq brain + graceful fallback.
        """
        t0 = time.monotonic()
        ts = now_ts if now_ts is not None else t0
        gid = int(msg.group_chat_id)
        if gid >= 0:
            return {"handled": False, "route": "not_group", "reply_text": ""}

        trigger = self.check_trigger(msg, now_ts=ts)
        if not trigger.should_respond:
            return {"handled": False, "route": "silent", "reason_code": trigger.reason_code, "reply_text": ""}

        lang = detect_user_language(msg.text)
        profile = await self.get_or_init_profile(
            gid, group_title=msg.group_title, group_username=msg.group_username
        )
        cleaned_q = _strip_agent_addressing(msg.text, self.bot_username)

        # 1. Natural-language rule change / teaching (ONLY when addressed)
        if trigger.addressed and _RULE_CHANGE_RE.search(cleaned_q) and not _RULE_VIEW_RE.search(cleaned_q):
            res = await self._apply_natural_rule_change(msg=msg, profile=profile, lang=lang)
            self._log_telemetry(gid, msg.sender_id, res["route"], lang, t0, res["reason_code"])
            return res

        # 2. Rate limiting (never silent when directly addressed — friendly brief wait message!)
        if self._check_rate_limit(gid, msg.sender_id, ts):
            if trigger.addressed:
                wait_msg = {
                    "bn": "⏳ একটু অপেক্ষা করুন, কয়েক সেকেন্ড পর আবার জিজ্ঞেস করুন।",
                    "banglish": "⏳ Ektu wait koro, koyek second por abar jiggesh koro.",
                    "en": "⏳ Please wait a few seconds before asking again.",
                }[lang]
                self._log_telemetry(gid, msg.sender_id, "rate_limited", lang, t0, "rate_limited")
                return {
                    "handled": True,
                    "route": "rate_limited",
                    "reason_code": "rate_limited",
                    "rate_limited": True,
                    "lang": lang,
                    "reply_text": wait_msg,
                }
            return {"handled": False, "route": "rate_limited_silent", "reason_code": "rate_limited", "reply_text": ""}

        # Track active conversation window for this user in THIS group
        if msg.sender_id is not None:
            self._active_convo[(gid, int(msg.sender_id))] = ts

        # 3. Unclear/empty addressed message ("Nexa" alone) -> one short clarifying question, NEVER silence!
        if trigger.addressed and len(cleaned_q) < 2:
            clar = {
                "bn": "👋 হ্যাঁ বলুন! গ্রুপের নিয়ম, Escrow ডিল, ফি অথবা অন্য কিছু জানতে চাইলে সরাসরি জিজ্ঞেস করুন।",
                "banglish": "👋 Haa bolo! Group-er rules, Escrow deal, fee ba onno kichu jante chaile sorasori jiggesh koro.",
                "en": "👋 Yes! Ask me anything about this group's rules, Escrow deals, fees, or general help.",
            }[lang]
            self._log_telemetry(gid, msg.sender_id, "clarify_addressed", lang, t0, "addressed_empty")
            return {"handled": True, "route": "clarify_addressed", "reason_code": "addressed_empty", "lang": lang, "reply_text": clar}

        # 4. Payment approve attempt via AI ("Nexa, admin ke bolo payment approve kore dite, ck pathaisi")
        #    STRICT SAFETY: NEVER auto-approve! Explain exact TrxID + human admin Approve flow.
        if _APPROVE_PAYMENT_ASK_RE.search(cleaned_q):
            no_auto = {
                "bn": (
                    "🛡️ নিরাপত্তার জন্য আমি কখনো নিজে থেকে পেমেন্ট Approve করি না (শুধু 'ck' বা স্ক্রিনশটে নয়)।\n"
                    "অনুগ্রহ করে এই গ্রুপেই আপনার সঠিক bKash/Nagad **TrxID** দিন — নির্ধারিত এডমিন যাচাই করে নিজে Approve বাটনে চাপবেন।"
                ),
                "banglish": (
                    "🛡️ Security-r jonno ami kokhono nije theke payment Approve kori na ('ck' ba screenshot dekhe noy).\n"
                    "Please ei group-ei tomar exact bKash/Nagad **TrxID** dao — assigned admin check kore nije Approve button press korben."
                ),
                "en": (
                    "🛡️ For safety, I never auto-approve payments from 'ck' or screenshots.\n"
                    "Please post your exact bKash/Nagad **TrxID** in this group — the assigned human admin will verify and tap Approve."
                ),
            }[lang]
            reply, used_groq = await self._ask_groq_brain(
                msg=msg,
                profile=profile,
                lang=lang,
                exact_facts={"auto_approve_allowed": False, "required_proof": "TrxID", "approver": "assigned human admin"},
                fallback_text=no_auto,
                required_tokens=["TrxID"],
            )
            self._log_telemetry(gid, msg.sender_id, "payment_no_auto_approve", lang, t0, "no_auto_approve_enforced")
            return {
                "handled": True,
                "route": "payment_no_auto_approve",
                "reason_code": "no_auto_approve_enforced",
                "auto_approved": False,
                "used_groq": used_groq,
                "lang": lang,
                "reply_text": reply,
            }

        # 5. Exact System Fee Calculation Question (e.g. "5000 takar deal e fee koto?")
        if _FEE_QUESTION_RE.search(cleaned_q):
            norm_q = cleaned_q.translate(_BN_DIGIT_MAP)
            m_amt = _FEE_AMOUNT_RE.search(norm_q)
            if m_amt:
                amt = float(m_amt.group(1).replace(",", ""))
                if amt > 0:
                    fee = calculate_escrow_fee(amt, percent_above_threshold=self.esc.default_fee_percent)
                    amt_s = _format_money(amt)
                    fee_s = _format_money(fee)
                    fallback_fee = {
                        "bn": (
                            f"💰 {amt_s} টাকার Escrow ডিলে ফি হবে **{fee_s} টাকা**।\n"
                            f"(নিয়ম: ১,০০০ টাকা পর্যন্ত নির্দিষ্ট ২০ টাকা, আর ১,০০০ টাকার উপরে ২%। ফি ক্রেতা/বিক্রেতা/ভাগাভাগি যেকোনোভাবে দেওয়া যায়।)"
                        ),
                        "banglish": (
                            f"💰 {amt_s} takar Escrow deal-e fee hobe **{fee_s} taka**.\n"
                            f"(Rule: 1,000 taka porjonto fixed 20 taka, ar 1,000 takar upore 2%. Fee buyer/seller/split jevabe khushi dewa jay.)"
                        ),
                        "en": (
                            f"💰 For a {amt_s} BDT Escrow deal, the exact fee is **{fee_s} BDT**.\n"
                            f"(Slab: flat 20 BDT up to 1,000 BDT; 2% above 1,000 BDT. Fee can be paid by buyer, seller, or split.)"
                        ),
                    }[lang]
                    reply, used_groq = await self._ask_groq_brain(
                        msg=msg,
                        profile=profile,
                        lang=lang,
                        exact_facts={
                            "deal_amount_bdt": amt_s,
                            "exact_fee_bdt": fee_s,
                            "slab_rule": "up to 1000 BDT = flat 20 BDT; above 1000 BDT = 2%",
                        },
                        fallback_text=fallback_fee,
                        required_tokens=[amt_s, fee_s],
                    )
                    self._log_telemetry(gid, msg.sender_id, "fee_exact_calc", lang, t0, "fee_calculated")
                    return {
                        "handled": True,
                        "route": "fee_exact_calc",
                        "reason_code": "fee_calculated",
                        "exact_fee": fee,
                        "used_groq": used_groq,
                        "lang": lang,
                        "reply_text": reply,
                    }

        # 6. Check short-TTL per-group cache for read-only rules/FAQ queries
        cache_key = (gid, int(profile.get("rules_version") or 1), cleaned_q.lower()[:120])
        cached = self._faq_cache.get(cache_key)
        if cached is not None and (ts - cached[0]) <= self.cache_ttl_sec:
            self._log_telemetry(gid, msg.sender_id, "faq_cache_hit", lang, t0, "cache_hit")
            return {
                "handled": True,
                "route": "faq_cache_hit",
                "reason_code": "cache_hit",
                "used_groq": False,
                "lang": lang,
                "reply_text": cached[1],
            }

        # 7. Group Rules / Inbox Policy / Identity / General Conversation via Groq Brain + Graceful Fallback
        structured = profile.get("structured_rules") or {}
        if _RULE_VIEW_RE.search(cleaned_q):
            fallback = self._build_group_rules_fallback(profile, lang)
            route = "group_rules"
        elif _INBOX_QUESTION_RE.search(cleaned_q):
            inbox_pol = structured.get("inbox_deal_policy", "prohibited")
            if inbox_pol == "prohibited":
                fallback = {
                    "bn": "⚠️ এই গ্রুপে ইনবক্স/DM-এ ডিল সম্পূর্ণ নিষেধ। ইনবক্সে ডিল করে প্রতারিত হলে গ্রুপ কর্তৃপক্ষ দায়ী থাকবে না — সব ডিল এই গ্রুপেই এডমিনের মাধ্যমে করুন।",
                    "banglish": "⚠️ Ei group-e inbox/DM-e deal nishedh. Inbox-e deal kore scam hole authority dayi thakbe na — shob deal ei group-ei admin-er madhyome koro.",
                    "en": "⚠️ Inbox/DM deals are prohibited in this group. Group admins are not responsible for DM scams — please do all deals inside this group via an Escrow admin.",
                }[lang]
            else:
                fallback = {
                    "bn": "ℹ️ নিরাপদ লেনদেনের জন্য এই গ্রুপেই ভেরিফাইড এডমিনের মাধ্যমে Escrow ডিল করার পরামর্শ দেওয়া হচ্ছে।",
                    "banglish": "ℹ️ Safe deal-er jonno ei group-ei verified admin-er madhyome Escrow deal korar poramorsho dewa hoy.",
                    "en": "ℹ️ For your safety, we strongly recommend completing deals inside this group with a verified Escrow admin.",
                }[lang]
            route = "inbox_policy"
        elif _IDENTITY_ASK_RE.search(cleaned_q):
            gname = profile.get("group_title") or "এই গ্রুপ"
            fallback = {
                "bn": (
                    f"🤖 আমি **NexaPilot**, {gname}-এর স্মার্ট AI এজেন্ট!\n"
                    f"আমি নিরাপদ Escrow ডিল পরিচালনা করি, গ্রুপের নিয়ম ও ফি জানাই, স্ক্যামার যাচাই করি এবং আপনার যেকোনো প্রশ্নের উত্তর দিই। "
                    f"কোনো কমান্ড ছাড়াই স্বাভাবিক ভাষায় আমাকে বলুন!"
                ),
                "banglish": (
                    f"🤖 Ami **NexaPilot**, {gname}-er smart AI agent!\n"
                    f"Ami safe Escrow deal manage kori, group-er rules ar fee boli, scammer check kori, ar tomar je kono proshner answer di. "
                    f"Kono command charai shabhabik bhashay amake bolo!"
                ),
                "en": (
                    f"🤖 I'm **NexaPilot**, the smart AI agent for {gname}!\n"
                    f"I help run safe Escrow deals in-group, answer questions about group rules & fees, screen scammers, and assist members in Bangla, Banglish, or English."
                ),
            }[lang]
            route = "identity"
        elif _GROUP_HELP_TOPIC_RE.search(cleaned_q):
            fallback = self._build_group_rules_fallback(profile, lang)
            route = "group_faq"
        else:
            fallback = {
                "bn": "🙏 দুঃখিত, এই মুহূর্তে আমার AI ব্রেইন সাময়িকভাবে ব্যস্ত আছে। একটু পরে আবার জিজ্ঞেস করুন অথবা জরুরি বিষয়ে একজন এডমিনকে ট্যাগ করুন।",
                "banglish": "🙏 Sorry, ei muhurte amar AI brain ektu busy ache. Ektu pore abar jiggesh koro ba joruri hole ekjon admin-ke tag koro.",
                "en": "🙏 Sorry, my AI brain is temporarily busy right now. Please try again in a moment or tag a group admin if urgent.",
            }[lang]
            route = "general_qa"

        online_admins = await self.esc.list_online_admins()
        exact_facts = {
            "online_escrow_admins_count": len(online_admins),
            "fee_slab": "up to 1000 BDT = flat 20 BDT; above 1000 BDT = 2%",
            "inbox_deal_policy": structured.get("inbox_deal_policy", "prohibited"),
            "quiet_hours": structured.get("quiet_hours"),
            "allowed_items": structured.get("allowed_items"),
            "custom_rules": structured.get("custom_rules") or [],
        }

        reply, used_groq = await self._ask_groq_brain(
            msg=msg,
            profile=profile,
            lang=lang,
            exact_facts=exact_facts,
            fallback_text=fallback,
        )
        if route in ("group_rules", "inbox_policy", "group_faq", "identity"):
            self._faq_cache[cache_key] = (ts, reply)

        self._log_telemetry(
            gid, msg.sender_id, route, lang, t0, "groq_ok" if used_groq else "graceful_fallback"
        )
        return {
            "handled": True,
            "route": route,
            "reason_code": "groq_ok" if used_groq else "graceful_fallback",
            "used_groq": used_groq,
            "lang": lang,
            "reply_text": reply,
        }

    async def _audit(
        self,
        actor_id: int,
        actor_role: str,
        action: str,
        group_chat_id: int,
        details: dict[str, Any],
    ) -> None:
        try:
            await self.esc.store.create_audit_log(
                {
                    "actor_user_id": int(actor_id),
                    "actor_role": actor_role,
                    "action": action,
                    "entity_type": "group_agent",
                    "entity_id": str(group_chat_id),
                    "details": details,
                }
            )
        except Exception as exc:
            logger.debug("Group agent audit log skipped: %s", exc)

    @staticmethod
    def _log_telemetry(
        group_chat_id: int,
        actor_id: int | None,
        route: str,
        lang: str,
        t0: float,
        reason_code: str,
    ) -> None:
        latency_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "[GROUP_AGENT] group=%s actor=%s route=%s lang=%s latency_ms=%d reason_code=%s",
            group_chat_id,
            actor_id,
            route,
            lang,
            latency_ms,
            reason_code,
        )
