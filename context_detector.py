from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("nexapilot.context_detector")

DEFAULT_COOLDOWN_SECONDS = 120.0

# Bangla / Banglish / English pattern groups
_INBOX_MENTION_RE = re.compile(
    r"(?:\binbox\b|\bdm\b|\bib\b|\bpm\b|ইনবক্স|ইনবক্সে|ইনবক্সের|ডিএম)",
    re.IGNORECASE,
)
_NEGATION_OR_WARNING_RE = re.compile(
    r"(?:করবেন\s*না|করো\s*না|কરો\s*না|করিও\s*না|যাবেন\s*না|পাঠাবেন\s*না|নিষেধ|মানা|সতর্ক|"
    r"\bkorben\s*na\b|\bkorona\b|\bkoro\s*na\b|\bjaben\s*na\b|\bna\s+korben\b|"
    r"\bdon'?t\b|\bdo\s+not\b|\bnever\b|\bno\s+dm\b|\bno\s+inbox\b|\bavoid\b|\bwarning\b)",
    re.IGNORECASE,
)
_INBOX_PROPOSAL_RE = re.compile(
    r"(?:আসো|আসুন|এসো|নক\s*দাও|মেসেজ\s*দাও|কথা\s*বলি|ডিল\s*করি|কিনবো|বেচবো|দাও\s*ইনবক্সে|"
    r"\basho\b|\baso\b|\bashen\b|\bcome\b|\bknock\b|\bmsg\b|\bmessage\b|\bdeal\s*kor|\bdeal\s*koro|"
    r"\btext\s*me\b|\bping\b|\bbuy\b|\bsell\b|\bdirect\b|\bpersonal\b)",
    re.IGNORECASE,
)
_SKIP_RE = re.compile(
    r"(?:^\s*(?:skip|স্কিপ)\b|\b(?:skip\s+korlam|skip\s+bhai|skip\s+bro|pass\s+korlam)\b|"
    r"দামে\s*পোষাচ্ছে\s*না|দাম\s*বেশি|পোষাবে\s*না|\bdame\s*posach?he\s*na\b|\bdam\s*beshi\b)",
    re.IGNORECASE,
)
_PRICE_OR_NEGOTIATION_RE = re.compile(
    r"(?:\b\d{2,6}\s*(?:tk|taka|bdt|k)?\b|টাকা|দাম|কত|ফাইনাল|\blast\b|\bfinal\b|\bprice\b|\bdam\b|\bkoto\b|\boffer\b|\bsell\b|\bbuy\b|কিনবো|বিক্রি)",
    re.IGNORECASE,
)
_PAYMENT_CHECK_RE = re.compile(
    r"(?:^\s*(?:ck|chk|check|চেক)\s*[!?.]*$|\b(?:ck|chk|check)\s*(?:koren|korun|koro|pls|please|bhai|bro|admin)?\b|"
    r"চেক\s*করেন|চেক\s*করুন|পাঠিয়েছি|পাঠাইছি|পাঠাই\s*দিছি|টাকা\s*দিছি|সেন্ড\s*করেছি|"
    r"\b(?:pathai\s*disi|pathaisi|pathiyechi|send\s*korsi|sent\s*money|payment\s*done|paid)\b)",
    re.IGNORECASE,
)
_QUESTION_RE = re.compile(r"(?:\?|কিভাবে|কেন|কখন|কোনটা|\bhow\b|\bwhy\b|\bwhat\b|\bki\b\s+korte)", re.IGNORECASE)


@dataclass
class ContextDecision:
    should_reply: bool
    action: str  # "silent" | "inbox_deal_warning" | "negotiation_skip" | "payment_check_request" | "clarify"
    intent: str
    confidence: float
    reason: str
    reply_text: str = ""
    notify_admin_id: int | None = None
    deal_id: str | None = None
    auto_approve: bool = False  # ALWAYS False — human admin approves payments
    cooldown_suppressed: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


class ContextAwareDetector:
    """
    Phase 2 Context-Aware Group Text Detector (Bangla + Banglish + English).
    Understands speaker role, active deal state, negation vs proposal, question vs statement,
    enforces per-user cooldowns, and logs every auto-reply reason to escrow_audit_logs.
    """

    def __init__(self, *, store: Any = None, cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS) -> None:
        self.store = store
        self.cooldown_seconds = float(cooldown_seconds)
        # (group_chat_id, sender_id, intent) -> last_trigger_monotonic_ts
        self._cooldowns: dict[tuple[int, int, str], float] = {}

    def _is_on_cooldown(self, group_chat_id: int, sender_id: int, intent: str, now_ts: float) -> bool:
        key = (int(group_chat_id), int(sender_id), intent)
        last = self._cooldowns.get(key)
        if last is not None and (now_ts - last) < self.cooldown_seconds:
            return True
        return False

    def _mark_cooldown(self, group_chat_id: int, sender_id: int, intent: str, now_ts: float) -> None:
        self._cooldowns[(int(group_chat_id), int(sender_id), intent)] = now_ts

    async def _log_auto_reply(
        self,
        *,
        group_chat_id: int,
        sender_id: int,
        sender_role: str,
        decision: ContextDecision,
        text_preview: str,
    ) -> None:
        if self.store is None:
            return
        try:
            await self.store.create_audit_log(
                {
                    "actor_user_id": int(sender_id),
                    "actor_role": sender_role,
                    "action": "context_auto_reply",
                    "entity_type": "group_message",
                    "entity_id": decision.deal_id or str(group_chat_id),
                    "details": {
                        "group_chat_id": int(group_chat_id),
                        "intent": decision.intent,
                        "action": decision.action,
                        "confidence": decision.confidence,
                        "reason": decision.reason,
                        "deal_id": decision.deal_id,
                        "auto_approve": False,
                        "text_preview": text_preview[:160],
                    },
                }
            )
        except Exception as exc:
            logger.warning("Failed to audit context auto-reply: %s", exc)

    async def analyze(
        self,
        *,
        group_chat_id: int,
        sender_id: int,
        sender_role: str,
        text: str,
        active_deals: list[dict[str, Any]] | None = None,
        recent_messages: list[str] | None = None,
        now_ts: float | None = None,
    ) -> ContextDecision:
        """
        Analyze a group message with full context before deciding whether to reply.
        sender_role: 'owner' | 'admin' | 'buyer' | 'seller' | 'member'
        """
        raw = str(text or "").strip()
        if not raw:
            return ContextDecision(False, "silent", "empty", 0.0, "Empty message")

        ts = now_ts if now_ts is not None else time.monotonic()
        role = str(sender_role or "member").strip().lower()
        deals = list(active_deals or [])
        recent = list(recent_messages or [])

        # Find sender's own active deals in this group (or any group if group_chat_id matches/None)
        sender_buyer_awaiting = [
            d
            for d in deals
            if int(d.get("buyer_id") or 0) == int(sender_id)
            and d.get("status") in ("awaiting_payment", "payment_partial")
        ]

        # ------------------------------------------------------------------
        # 1. Payment Check Claim ("ck" / "check" / "পাঠিয়েছি")
        #    ONLY triggers if sender is the BUYER of an active awaiting_payment deal!
        #    NEVER auto-approves; asks buyer for TrxID and notifies assigned admin.
        # ------------------------------------------------------------------
        if _PAYMENT_CHECK_RE.search(raw):
            if sender_buyer_awaiting:
                deal = sender_buyer_awaiting[0]
                did = str(deal["id"])
                aid = int(deal["assigned_admin_id"]) if deal.get("assigned_admin_id") else None
                if self._is_on_cooldown(group_chat_id, sender_id, "payment_check_request", ts):
                    return ContextDecision(
                        False,
                        "silent",
                        "payment_check_request",
                        0.92,
                        "Cooldown active for buyer payment check prompt.",
                        deal_id=did,
                        cooldown_suppressed=True,
                    )
                self._mark_cooldown(group_chat_id, sender_id, "payment_check_request", ts)
                payable = float(deal.get("buyer_total_payable") or deal.get("amount") or 0)
                decision = ContextDecision(
                    should_reply=True,
                    action="payment_check_request",
                    intent="payment_check_request",
                    confidence=0.95,
                    reason=f"Active awaiting_payment buyer sent payment check cue for deal {did}; requesting TrxID in group and tagging admin (no DM, no auto-approve).",
                    reply_text=(
                        f"💳 ডিল {did} ({payable:.2f} টাকা): পেমেন্ট ভেরিফাই করতে এই গ্রুপেই `/trx {did} bkash <TrxID>` "
                        f"লিখে সঠিক TrxID দিন (স্ক্রিনশট গ্রহণযোগ্য নয়, PIN/OTP কখনো দেবেন না)। "
                        f"এডমিন (ID: {aid or 'Assigned'}) গ্রুপেই যাচাই করে Approve করবেন।"
                    ),
                    notify_admin_id=aid,
                    deal_id=did,
                    auto_approve=False,
                    meta={"deal_status": deal.get("status"), "group_only": True},
                )
                await self._log_auto_reply(
                    group_chat_id=group_chat_id,
                    sender_id=sender_id,
                    sender_role="buyer",
                    decision=decision,
                    text_preview=raw,
                )
                return decision

            # Not an awaiting_payment buyer -> stay silent (avoid false alerts!)
            return ContextDecision(
                False,
                "silent",
                "payment_check_ignored",
                0.85,
                "Check/ck cue ignored because sender has no active awaiting_payment deal as buyer.",
            )

        # ------------------------------------------------------------------
        # 2. Inbox / DM Deal Proposal Warning
        #    MUST distinguish negation/warning ("inbox-এ ডিল করবেন না") and admin rules!
        # ------------------------------------------------------------------
        if _INBOX_MENTION_RE.search(raw):
            if role in ("owner", "admin"):
                return ContextDecision(
                    False,
                    "silent",
                    "admin_inbox_announcement",
                    0.95,
                    "Admin/Owner message mentioning inbox/DM is treated as announcement/guidance, not a violation.",
                )
            if _NEGATION_OR_WARNING_RE.search(raw):
                return ContextDecision(
                    False,
                    "silent",
                    "inbox_negation_or_warning",
                    0.94,
                    "Message contains negation/warning advising against inbox deals — no false alert.",
                )
            if _QUESTION_RE.search(raw) and not _INBOX_PROPOSAL_RE.search(raw):
                return ContextDecision(
                    False,
                    "silent",
                    "inbox_question",
                    0.80,
                    "Question mentioning inbox without deal proposal — staying silent.",
                )
            if _INBOX_PROPOSAL_RE.search(raw):
                if self._is_on_cooldown(group_chat_id, sender_id, "inbox_deal_warning", ts):
                    return ContextDecision(
                        False,
                        "silent",
                        "inbox_deal_warning",
                        0.90,
                        "Cooldown active for inbox deal warning.",
                        cooldown_suppressed=True,
                    )
                self._mark_cooldown(group_chat_id, sender_id, "inbox_deal_warning", ts)
                decision = ContextDecision(
                    should_reply=True,
                    action="inbox_deal_warning",
                    intent="inbox_deal_warning",
                    confidence=0.91,
                    reason="Non-admin proposed moving a deal/trade into private inbox/DM (violates group-only rule).",
                    reply_text=(
                        "⚠️ গ্রুপ-অনলি নিয়ম: সব Escrow ডিল ও টাকা-পয়সার কথা শুধুমাত্র এই গ্রুপেই হবে। "
                        "বট বা কারো ইনবক্স/DM-এ ডিল করলে কর্তৃপক্ষ কোনোভাবেই দায়ী থাকবে না। "
                        "নিরাপদ লেনদেনের জন্য গ্রুপেই `/deal` ব্যবহার করুন।"
                    ),
                )
                await self._log_auto_reply(
                    group_chat_id=group_chat_id,
                    sender_id=sender_id,
                    sender_role=role,
                    decision=decision,
                    text_preview=raw,
                )
                return decision

            return ContextDecision(
                False,
                "silent",
                "inbox_uncertain",
                0.45,
                "Inbox mentioned without clear deal proposal — staying silent to avoid false positive.",
            )

        # ------------------------------------------------------------------
        # 3. "skip" / Price Negotiation Declined
        #    ONLY in ongoing price/negotiation context!
        # ------------------------------------------------------------------
        if _SKIP_RE.search(raw):
            has_neg_context = bool(_PRICE_OR_NEGOTIATION_RE.search(raw)) or any(
                _PRICE_OR_NEGOTIATION_RE.search(m) for m in recent[-5:]
            )
            if has_neg_context:
                if self._is_on_cooldown(group_chat_id, sender_id, "negotiation_skip", ts):
                    return ContextDecision(
                        False,
                        "silent",
                        "negotiation_skip",
                        0.85,
                        "Cooldown active for negotiation skip.",
                        cooldown_suppressed=True,
                    )
                self._mark_cooldown(group_chat_id, sender_id, "negotiation_skip", ts)
                decision = ContextDecision(
                    should_reply=True,
                    action="negotiation_skip",
                    intent="negotiation_skip",
                    confidence=0.86,
                    reason="Negotiation/price skip detected with recent price context.",
                    reply_text="ℹ️ দামে বনিবনা না হলে সমস্যা নেই — নতুন দামে রাজি হলে `/deal` দিয়ে নিরাপদ Escrow শুরু করতে পারেন।",
                )
                await self._log_auto_reply(
                    group_chat_id=group_chat_id,
                    sender_id=sender_id,
                    sender_role=role,
                    decision=decision,
                    text_preview=raw,
                )
                return decision

            return ContextDecision(
                False,
                "silent",
                "skip_no_negotiation_context",
                0.80,
                "Word 'skip' used outside any price/negotiation context — staying silent.",
            )

        return ContextDecision(False, "silent", "none", 0.0, "No contextual trigger matched.")
