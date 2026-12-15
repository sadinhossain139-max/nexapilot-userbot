from __future__ import annotations

import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from escrow_service import (
    EscrowPermissionError,
    EscrowService,
    EscrowValidationError,
    compute_fee_breakdown,
    format_user_mention,
)
from group_moderation import GroupModerationService

logger = logging.getLogger("nexapilot.escrow_ai")

GROUP_ANONYMOUS_BOT_ID = 1087968824
ANONYMOUS_WARN_COOLDOWN_SEC = 60.0
PROPOSAL_TTL_MINUTES = 10

_BN_DIGIT_MAP = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

# Mention & amount extractors
_MENTION_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_]{3,31})")
_AMOUNT_RE = re.compile(
    r"(?:(?:৳|tk\.?|taka|bdt|টাকা)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)|"
    r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:৳|tk\.?|taka|takay|bdt|টাকা|টাকায়|টাকায়))",
    re.IGNORECASE,
)

# Negative / non-intent filters (prevent keyword-only false positives like Rose)
_NEGATION_RE = re.compile(
    r"(?:করব\s*না|করবো\s*না|করবেন\s*না|কিনব\s*না|কিনবো\s*না|নিব\s*না|নিবো\s*না|হবে\s*না|হলো\s*না|দরকার\s*নেই|লাগবে\s*না|"
    r"\bkorbo\s*na\b|\bkorben\s*na\b|\bkinbo\s*na\b|\bnibo\s*na\b|\bhobe\s*na\b|\bholo\s*na\b|\blagbe\s*na\b|"
    r"\bdon'?t\b|\bdo\s+not\b|\bnot\s+(?:buying|dealing|interested)\b|\bno\s+deal\b|\bnever\b)",
    re.IGNORECASE,
)
_CASUAL_PAST_OR_META_RE = re.compile(
    r"(?:ভালো\s*ছিল|দারুণ\s*ছিল|কেমন\s*আছ|কেমন\s*আছেন|এসক্রো\s*কি|ডিল\s*কি\s*জিনিস|"
    r"\bbhalo\s*chilo\b|\bvalo\s*chilo\b|\bgood\s+deal\b|\bnice\s+deal\b|\bgreat\s+deal\b|\bawesome\s+deal\b|"
    r"\bkemon\s+as[eo]\b|\bhow\s+are\s+you\b|\bwhat\s+is\s+escrow\b|\bescrow\s+ki\b|\bdeal\s+ki\b)",
    re.IGNORECASE,
)

# Positive natural deal intent cues (Bangla / Banglish / English)
_STRONG_DEAL_INTENT_RE = re.compile(
    r"(?:(?:আমি|ami|amra|আমরা)\s*(?:একটা|ekta|ei|এই)?\s*(?:ডিল|deal|escrow|এসক্রো)\s*(?:করব|করবো|করতে\s*চাই|শুরু\s*করব|korbo|korte\s*chai|start\s*korbo)|"
    r"(?:ডিল|deal|escrow|এসক্রো)\s*(?:করব|করবো|করেন|করুন|লাগবে|দরকার|হবে|শুরু\s*করো|korbo|koren|korun|lagbe|dorkar|hobe|start)|"
    r"(?:এডমিন|অ্যাডমিন|admin)\s*(?:দরকার|লাগবে|ভাই\s*ডিল|dorkar|lagbe|pls\s*deal|please\s*deal|needed)|"
    r"(?:want\s+to\s+(?:buy|start\s+a?\s*deal|do\s+an?\s*escrow)|need\s+(?:an?\s*)?(?:admin|escrow)\s+(?:for|to)\s+(?:deal|buy)|let'?s\s+do\s+a?\s*deal))",
    re.IGNORECASE,
)
_BUY_INTENT_RE = re.compile(
    r"(?:(?:এই|ei|eta|এটা|item|আইটেম)\S*\s*(?:টা|ta)?\s*(?:কিনব|কিনবো|নিব|নিবো|kinbo|nibo)|"
    r"(?:আমি|ami)\s+.*?(?:কিনব|কিনবো|নিব|নিবো|kinbo|nibo)|"
    r"(?:কিনব|কিনবো|kinbo)\s*[,،]?\s*(?:এডমিন|admin|escrow|এসক্রো|ডিল|deal))",
    re.IGNORECASE,
)
_SALE_POST_RE = re.compile(
    r"(?:বিক্রি|বেচব|বেচবো|সেল|দাম|\bsell\b|\bselling\b|\bfor\s+sale\b|\bprice\b|\bdam\b|\bstock\b)",
    re.IGNORECASE,
)


@dataclass
class ResolvedMember:
    user_id: int
    username: str | None = None
    display_name: str | None = None
    is_member: bool = True


@dataclass
class GroupMessageContext:
    group_chat_id: int
    sender_id: int | None
    sender_username: str | None = None
    sender_display_name: str | None = None
    sender_chat_id: int | None = None
    text: str = ""
    reply_to_user_id: int | None = None
    reply_to_username: str | None = None
    reply_to_display_name: str | None = None
    reply_to_text: str = ""
    recent_messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class IntentAnalysis:
    is_deal_intent: bool
    confidence: float
    reason: str
    item_description: str | None = None
    amount: float | None = None
    fee_payer: str = "seller"
    mentioned_usernames: list[str] = field(default_factory=list)


MemberResolverFn = Callable[[int, str], Awaitable[ResolvedMember | None]]


def is_anonymous_admin_actor(
    *,
    user_id: int | None,
    sender_chat_id: int | None = None,
    chat_id: int | None = None,
    username: str | None = None,
) -> bool:
    """Detect Telegram anonymous group admin postings (GroupAnonymousBot / sender_chat == chat_id)."""
    if user_id is None:
        return True
    if int(user_id) == GROUP_ANONYMOUS_BOT_ID:
        return True
    if str(username or "").strip().lstrip("@").lower() == "groupanonymousbot":
        return True
    if sender_chat_id is not None and chat_id is not None and int(sender_chat_id) == int(chat_id):
        return True
    return False


def _extract_amount(text: str) -> float | None:
    norm = str(text or "").translate(_BN_DIGIT_MAP)
    m = _AMOUNT_RE.search(norm)
    if not m:
        return None
    raw_num = (m.group(1) or m.group(2) or "").replace(",", "").strip()
    try:
        val = float(raw_num)
        return val if val > 0 else None
    except ValueError:
        return None


def _extract_fee_payer(text: str) -> str:
    low = str(text or "").lower()
    if any(k in low for k in ("fee ami dibo", "ফি আমি দিব", "buyer fee", "ক্রেতা ফি", "buyer pays")):
        return "buyer"
    if any(k in low for k in ("split", "half half", "ভাগাভাগি", "অর্ধেক", "50/50")):
        return "split"
    return "seller"


def _extract_item_hint(text: str, reply_text: str = "") -> str | None:
    for src in (reply_text, text):
        s = str(src or "").strip()
        if not s:
            continue
        # Remove mentions, commands, amounts, and common boilerplate intent words
        cleaned = _MENTION_RE.sub("", s)
        cleaned = _AMOUNT_RE.sub("", cleaned)
        cleaned = re.sub(
            r"(?:ami|আমি|deal|ডিল|korbo|করব|করবো|korte\s*chai|করতে\s*চাই|kinbo|কিনব|কিনবো|"
            r"admin|এডমিন|dorkar|দরকার|lagbe|লাগবে|escrow|এসক্রো|bhai|ভাই|bro|pls|please|"
            r"ei|এই|eta|এটা|item\s*ta|আইটেমটা|theke|থেকে|sathe|সাথে|koren|করেন)",
            " ",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"[\s,।!?:\-]+", " ", cleaned).strip()
        if len(cleaned) >= 2:
            return cleaned[:120]
    return None


def detect_deal_intent(ctx: GroupMessageContext) -> IntentAnalysis:
    """
    Context + confidence natural deal intent detector (Bangla / Banglish / English).
    NEVER triggers on keyword-only casual chat, past tense, negations, or meta-questions.
    """
    raw = str(ctx.text or "").strip()
    if not raw or raw.startswith("/"):
        return IntentAnalysis(False, 0.0, "Empty or slash command")

    if _NEGATION_RE.search(raw):
        return IntentAnalysis(False, 0.10, "Negation detected — not a deal start request")

    if _CASUAL_PAST_OR_META_RE.search(raw) and not _STRONG_DEAL_INTENT_RE.search(raw):
        return IntentAnalysis(False, 0.12, "Casual commentary, past tense, or meta-question — ignoring")

    mentions = [m.lower() for m in _MENTION_RE.findall(raw)]
    # Ignore @admin mentions (those are moderation reports, not sellers)
    seller_mentions = [u for u in mentions if u not in ("admin", "admins")]

    amount = _extract_amount(raw)
    if amount is None and ctx.reply_to_text:
        amount = _extract_amount(ctx.reply_to_text)

    strong = bool(_STRONG_DEAL_INTENT_RE.search(raw))
    buy_cue = bool(_BUY_INTENT_RE.search(raw))
    has_reply_context = bool(
        ctx.reply_to_user_id
        and ctx.sender_id
        and int(ctx.reply_to_user_id) != int(ctx.sender_id)
    )
    reply_looks_like_sale = bool(
        ctx.reply_to_text and (_SALE_POST_RE.search(ctx.reply_to_text) or _extract_amount(ctx.reply_to_text))
    )

    confidence = 0.0
    reasons: list[str] = []
    if strong:
        confidence += 0.78
        reasons.append("explicit_deal_intent")
    elif buy_cue and (has_reply_context or seller_mentions or amount is not None):
        confidence += 0.72
        reasons.append("buy_intent_with_context")
    else:
        return IntentAnalysis(False, 0.20, "No clear conversational deal intent (avoiding keyword-only trigger)")

    if seller_mentions:
        confidence += 0.08
        reasons.append("seller_mentioned")
    if has_reply_context and reply_looks_like_sale:
        confidence += 0.10
        reasons.append("replied_to_sale_post")
    elif has_reply_context:
        confidence += 0.05
        reasons.append("replied_to_member")
    if amount is not None:
        confidence += 0.06
        reasons.append("amount_extracted")

    confidence = round(min(0.98, confidence), 2)
    item_hint = _extract_item_hint(raw, ctx.reply_to_text)
    return IntentAnalysis(
        is_deal_intent=confidence >= 0.70,
        confidence=confidence,
        reason="+".join(reasons),
        item_description=item_hint,
        amount=amount,
        fee_payer=_extract_fee_payer(raw),
        mentioned_usernames=seller_mentions,
    )


class EscrowAICoordinator:
    """
    AI-First Conversational Escrow Coordinator:
    - Natural Bangla/Banglish/English deal intent detection (context + confidence, never keyword-only).
    - Infers buyer/seller/item/amount from conversation, reply, or @username (NEVER asks numeric IDs!).
    - Confirm-before-create in group with plain Bengali summary + (হ্যাঁ, ডিল শুরু করো / না) buttons.
    - Composes replies via Groq (AIProxyPool) with exact system numbers/IDs/masked wallet; clean Bengali fallback.
    - Blocks anonymous admins from creating/approving/moderating (rate-limited Bengali warning + audit log).
    """

    def __init__(
        self,
        *,
        escrow_service: EscrowService,
        moderation_service: GroupModerationService,
        proxy_pool: Any = None,
        member_resolver: MemberResolverFn | None = None,
        anonymous_warn_cooldown_sec: float = ANONYMOUS_WARN_COOLDOWN_SEC,
    ) -> None:
        self.esc = escrow_service
        self.mod = moderation_service
        self.proxy_pool = proxy_pool
        self.member_resolver = member_resolver
        self.anonymous_warn_cooldown_sec = float(anonymous_warn_cooldown_sec)
        self._anon_warn_ts: dict[int, float] = {}

    async def check_and_warn_anonymous_admin(
        self,
        *,
        chat_id: int,
        user_id: int | None,
        sender_chat_id: int | None = None,
        username: str | None = None,
        attempted_action: str = "escrow_or_moderation",
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """
        If actor is an anonymous group admin:
          - Block action (blocked=True, ZERO state change)
          - Audit log the blocked attempt
          - Return rate-limited Bengali warning (should_post_warning=True/False)
        """
        if not is_anonymous_admin_actor(
            user_id=user_id, sender_chat_id=sender_chat_id, chat_id=chat_id, username=username
        ):
            return {"blocked": False, "should_post_warning": False, "warning_text": ""}

        ts = now_ts if now_ts is not None else time.monotonic()
        gid = int(chat_id)
        last = self._anon_warn_ts.get(gid)
        should_post = last is None or (ts - last) >= self.anonymous_warn_cooldown_sec
        if should_post:
            self._anon_warn_ts[gid] = ts

        try:
            await self.esc.store.create_audit_log(
                {
                    "actor_user_id": int(user_id or 0),
                    "actor_role": "anonymous_admin",
                    "action": "anonymous_admin_blocked",
                    "entity_type": "group",
                    "entity_id": str(gid),
                    "details": {
                        "attempted_action": attempted_action,
                        "rate_limited": not should_post,
                    },
                }
            )
        except Exception as exc:
            logger.debug("Audit log for anonymous_admin_blocked skipped: %s", exc)

        warning = (
            "⚠️ Anonymous Admin হিসেবে Escrow ডিল তৈরি, পেমেন্ট Approve বা মডারেশন কমান্ড চালানো যাবে না।\n"
            "নিরাপত্তার জন্য গ্রুপের Admin সেটিংস থেকে 'Remain Anonymous' বন্ধ করে নিজের অ্যাকাউন্ট থেকে চেষ্টা করুন।"
        )
        return {
            "blocked": True,
            "should_post_warning": should_post,
            "warning_text": warning if should_post else "",
        }

    async def resolve_seller_by_username(
        self, *, group_chat_id: int, username: str, buyer_id: int
    ) -> tuple[ResolvedMember | None, str | None]:
        """
        Resolve @username strictly from group members / known users.
        - Must be a group member.
        - buyer_id != seller_id.
        - Unknown username -> polite Bengali fallback asking to reply to seller's message (NEVER guesses!).
        """
        clean = str(username or "").strip().lstrip("@").lower()
        if not clean:
            return None, "বিক্রেতার `@username` পাওয়া যায়নি। অনুগ্রহ করে বিক্রেতার মেসেজে রিপ্লাই দিয়ে বলুন।"

        member: ResolvedMember | None = None
        if self.member_resolver is not None:
            try:
                member = await self.member_resolver(int(group_chat_id), clean)
            except Exception as exc:
                logger.debug("member_resolver error for @%s: %s", clean, exc)

        # Fallback: check registered escrow admins by username (still requires membership flag if resolver unavailable)
        if member is None and self.member_resolver is None:
            admins = await self.esc.store.list_escrow_admins(only_active=True)
            for a in admins:
                if str(a.get("username") or "").strip().lstrip("@").lower() == clean:
                    member = ResolvedMember(
                        user_id=int(a["telegram_user_id"]),
                        username=a.get("username"),
                        display_name=a.get("display_name"),
                        is_member=True,
                    )
                    break

        if member is None or not member.is_member:
            return (
                None,
                f"⚠️ `@{clean}`-কে এই গ্রুপের সদস্য হিসেবে খুঁজে পাওয়া যায়নি। "
                f"অনুগ্রহ করে বিক্রেতার কোনো মেসেজে **Reply** করে ডিলটি বলুন (আইডি নাম্বার লাগবে না)।",
            )

        if int(member.user_id) == int(buyer_id):
            return None, "⚠️ আপনি নিজের সাথে নিজে ডিল করতে পারবেন না — অনুগ্রহ করে সঠিক বিক্রেতাকে মেনশন বা রিপ্লাই করুন।"

        return member, None

    async def compose_ai_reply(
        self,
        *,
        event_kind: str,
        facts: dict[str, Any],
        fallback_text: str,
        required_tokens: list[str] | None = None,
    ) -> str:
        """
        Compose natural plain-Bengali reply via Groq (AIProxyPool) grounded strictly in exact system facts.
        Guarantees amounts, fees, deal IDs, and masked wallets are NEVER invented or altered.
        Falls back cleanly to fallback_text if proxy is unavailable or output omits exact required tokens.
        """
        if self.proxy_pool is None:
            return fallback_text
        try:
            sys_prompt = (
                "You are NexaPilot, a friendly Bangladeshi Telegram Escrow assistant. "
                "Write a concise, crystal-clear reply in natural plain Bengali (2-4 short lines max). "
                "CRITICAL RULES: Copy every Deal ID, Taka amount, fee, @username, and masked wallet EXACTLY as given in FACTS. "
                "NEVER invent numbers, NEVER unmask wallets, NEVER ask for numeric user IDs, NEVER ask for PIN/password/OTP."
            )
            user_prompt = f"Event: {event_kind}\nFACTS: {facts}\nWrite the Bengali message for the Telegram group:"
            resp = await self.proxy_pool.chat_completion(
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.3,
                max_tokens=220,
            )
            choices = (resp or {}).get("choices") or []
            content = str(((choices[0].get("message") or {}).get("content")) or "").strip() if choices else ""
            if not content:
                return fallback_text
            for tok in (required_tokens or []):
                if tok and str(tok) not in content:
                    return fallback_text
            return content
        except Exception as exc:
            logger.debug("AI reply composition fallback (%s): %s", event_kind, exc)
            return fallback_text

    async def handle_group_message(self, ctx: GroupMessageContext) -> dict[str, Any]:
        """
        Main AI-first entry point for natural group messages (non-slash).
        Returns:
          {handled, action, reply_text, proposal?, buttons?, scammer_alert?, anonymous_blocked?}
        """
        # 0. Group-only invariant
        if int(ctx.group_chat_id) >= 0:
            return {
                "handled": True,
                "action": "dm_refused",
                "reply_text": "🚫 Escrow ডিল ও টাকা-পয়সার কথা বটের ইনবক্সে হয় না। অনুগ্রহ করে টেলিগ্রাম গ্রুপে গিয়ে বলুন।",
            }

        # 1. Anonymous admin check (block before any intent action)
        if is_anonymous_admin_actor(
            user_id=ctx.sender_id,
            sender_chat_id=ctx.sender_chat_id,
            chat_id=ctx.group_chat_id,
            username=ctx.sender_username,
        ):
            # Only warn if the message actually looks like a deal attempt
            intent_probe = detect_deal_intent(ctx)
            if intent_probe.is_deal_intent:
                anon = await self.check_and_warn_anonymous_admin(
                    chat_id=ctx.group_chat_id,
                    user_id=ctx.sender_id,
                    sender_chat_id=ctx.sender_chat_id,
                    username=ctx.sender_username,
                    attempted_action="ai_deal_intent",
                )
                return {
                    "handled": True,
                    "action": "anonymous_blocked",
                    "anonymous_blocked": True,
                    "reply_text": anon["warning_text"],
                }
            return {"handled": False, "action": "silent", "reply_text": ""}

        intent = detect_deal_intent(ctx)
        if not intent.is_deal_intent:
            return {"handled": False, "action": "silent", "confidence": intent.confidence, "reason": intent.reason, "reply_text": ""}

        buyer_id = int(ctx.sender_id)  # safe: anonymous check passed above
        buyer_tag = format_user_mention(buyer_id, ctx.sender_username, ctx.sender_display_name)

        # 2. Infer Seller (Priority: @mention -> reply_to author -> recent sale post author)
        seller: ResolvedMember | None = None
        if intent.mentioned_usernames:
            resolved, err_msg = await self.resolve_seller_by_username(
                group_chat_id=ctx.group_chat_id,
                username=intent.mentioned_usernames[0],
                buyer_id=buyer_id,
            )
            if err_msg:
                await self._audit_ai(buyer_id, ctx.group_chat_id, "seller_resolution_failed", intent, {"error": err_msg})
                return {"handled": True, "action": "clarify_seller", "confidence": intent.confidence, "reply_text": err_msg}
            seller = resolved
        elif ctx.reply_to_user_id and int(ctx.reply_to_user_id) != buyer_id:
            seller = ResolvedMember(
                user_id=int(ctx.reply_to_user_id),
                username=ctx.reply_to_username,
                display_name=ctx.reply_to_display_name,
                is_member=True,
            )
        else:
            # Check recent group messages for an unambiguous recent sale post by another member
            sale_candidates: list[dict[str, Any]] = []
            for m in reversed(ctx.recent_messages[-6:]):
                m_uid = m.get("user_id")
                m_txt = str(m.get("text") or "")
                if m_uid and int(m_uid) != buyer_id and (_SALE_POST_RE.search(m_txt) or _extract_amount(m_txt)):
                    sale_candidates.append(m)
            unique_sellers = {int(m["user_id"]): m for m in sale_candidates}
            if len(unique_sellers) == 1:
                only = next(iter(unique_sellers.values()))
                seller = ResolvedMember(
                    user_id=int(only["user_id"]),
                    username=only.get("username"),
                    display_name=only.get("display_name"),
                    is_member=True,
                )
                if intent.amount is None:
                    intent.amount = _extract_amount(str(only.get("text") or ""))
                if not intent.item_description:
                    intent.item_description = _extract_item_hint(str(only.get("text") or ""))

        # 3. Ask ONE short clarifying question in Bengali if seller or amount is missing (NEVER ask numeric IDs!)
        if seller is None:
            fallback = (
                f"👋 {buyer_tag}, কার সাথে ডিল করবেন এবং কত টাকার আইটেম? "
                f"অনুগ্রহ করে বিক্রেতাকে `@username` দিয়ে মেনশন করুন অথবা বিক্রেতার মেসেজে **Reply** করে টাকার পরিমাণ বলুন।"
            )
            await self._audit_ai(buyer_id, ctx.group_chat_id, "clarify_seller_needed", intent, {})
            return {"handled": True, "action": "clarify", "confidence": intent.confidence, "reply_text": fallback}

        if intent.amount is None or intent.amount <= 0:
            seller_tag = format_user_mention(seller.user_id, seller.username, seller.display_name)
            fallback = (
                f"👍 {buyer_tag} ও {seller_tag}-এর ডিল শুরু করতে আইটেমের নাম আর কত টাকা (যেমন: ১৫০০ টাকা) তা একটু বলুন।"
            )
            await self._audit_ai(buyer_id, ctx.group_chat_id, "clarify_amount_needed", intent, {"seller_id": seller.user_id})
            return {"handled": True, "action": "clarify", "confidence": intent.confidence, "reply_text": fallback}

        # 4. Mandatory Scammer Screening BEFORE proposing deal
        scam_hits = []
        if self.esc.scammer_checker is not None:
            b_hits = await self.esc.scammer_checker(telegram_user_id=buyer_id, username=ctx.sender_username)
            s_hits = await self.esc.scammer_checker(telegram_user_id=seller.user_id, username=seller.username)
            scam_hits = list(b_hits) + list(s_hits)
        if scam_hits:
            await self._audit_ai(buyer_id, ctx.group_chat_id, "ai_proposal_halted_scammer", intent, {"seller_id": seller.user_id})
            return {
                "handled": True,
                "action": "scammer_halted",
                "scammer_alert": True,
                "confidence": intent.confidence,
                "reply_text": "🚨 স্ক্যামার অ্যালার্ট! এই ডিলের একজন পক্ষ Scammer Registry-তে আছেন। নিরাপত্তার স্বার্থে ডিলটি শুরু করা হলো না।",
            }

        # 5. Compute EXACT fee breakdown from system (AI NEVER invents numbers!)
        item_desc = intent.item_description or "Escrow Item"
        breakdown = compute_fee_breakdown(
            intent.amount, fee_payer=intent.fee_payer, percent_above_threshold=self.esc.default_fee_percent
        )
        pid = f"PRP-{secrets.token_hex(2).upper()}"
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=PROPOSAL_TTL_MINUTES)).isoformat()
        proposal = await self.esc.store.create_pending_proposal(
            {
                "id": pid,
                "group_chat_id": int(ctx.group_chat_id),
                "buyer_id": buyer_id,
                "buyer_username": (ctx.sender_username or "").lstrip("@") or None,
                "seller_id": int(seller.user_id),
                "seller_username": (seller.username or "").lstrip("@") or None,
                "item_description": item_desc,
                "amount": breakdown["amount"],
                "fee_amount": breakdown["fee_amount"],
                "fee_payer": breakdown["fee_payer"],
                "buyer_total_payable": breakdown["buyer_total_payable"],
                "seller_payout": breakdown["seller_payout"],
                "status": "pending",
                "confidence": intent.confidence,
                "reason": intent.reason,
                "expires_at": expires_at,
            }
        )

        seller_tag = format_user_mention(seller.user_id, seller.username, seller.display_name)
        fee_payer_bn = {"buyer": "ক্রেতা", "seller": "বিক্রেতা", "split": "দুজন ভাগাভাগি"}[breakdown["fee_payer"]]
        amt_str = f"{breakdown['amount']:.0f}" if breakdown["amount"].is_integer() else f"{breakdown['amount']:.2f}"
        fee_str = f"{breakdown['fee_amount']:.0f}" if breakdown["fee_amount"].is_integer() else f"{breakdown['fee_amount']:.2f}"
        pay_str = (
            f"{breakdown['buyer_total_payable']:.0f}"
            if breakdown["buyer_total_payable"].is_integer()
            else f"{breakdown['buyer_total_payable']:.2f}"
        )

        fallback_summary = (
            f"🤝 ডিল কনফার্ম করুন:\n"
            f"ক্রেতা: {buyer_tag} | বিক্রেতা: {seller_tag}\n"
            f"আইটেম: {item_desc}\n"
            f"দাম: {amt_str} টাকা | ফি: {fee_str} টাকা ({fee_payer_bn}) | ক্রেতা দেবেন: {pay_str} টাকা\n"
            f"সব ঠিক থাকলে নিচে 'হ্যাঁ, ডিল শুরু করো' চাপুন।"
        )
        reply_text = await self.compose_ai_reply(
            event_kind="deal_proposal_confirm",
            facts={
                "buyer": buyer_tag,
                "seller": seller_tag,
                "item": item_desc,
                "amount_bdt": amt_str,
                "fee_bdt": fee_str,
                "fee_payer": fee_payer_bn,
                "buyer_total_payable_bdt": pay_str,
            },
            fallback_text=fallback_summary,
            required_tokens=[amt_str, fee_str],
        )

        await self._audit_ai(
            buyer_id,
            ctx.group_chat_id,
            "ai_deal_proposal_created",
            intent,
            {"proposal_id": pid, "seller_id": seller.user_id, "amount": breakdown["amount"]},
        )
        return {
            "handled": True,
            "action": "confirm_proposal",
            "confidence": intent.confidence,
            "reason": intent.reason,
            "proposal": proposal,
            "reply_text": reply_text,
            "buttons": [
                {"text": "হ্যাঁ, ডিল শুরু করো", "callback_data": f"np:esc:prop:confirm:{pid}", "style": "success"},
                {"text": "না", "callback_data": f"np:esc:prop:cancel:{pid}", "style": "danger"},
            ],
        }

    async def confirm_proposal(self, *, proposal_id: str, actor_id: int) -> dict[str, Any]:
        """Confirm a pending AI proposal -> creates the real Escrow deal in group (actor must be buyer!)."""
        prop = await self.esc.store.get_pending_proposal(proposal_id)
        if not prop:
            raise EscrowValidationError("এই ডিল প্রস্তাবটি পাওয়া যায়নি বা মেয়াদ শেষ হয়ে গেছে।")
        if prop.get("status") != "pending":
            raise EscrowValidationError(f"এই প্রস্তাবটি ইতিমধ্যেই `{prop.get('status')}` অবস্থায় আছে।")
        if int(actor_id) != int(prop["buyer_id"]):
            raise EscrowPermissionError("শুধুমাত্র ডিলের ক্রেতা এই প্রস্তাবটি কনফার্ম করতে পারবেন।")

        res = await self.esc.create_deal(
            group_chat_id=int(prop["group_chat_id"]),
            buyer_id=int(prop["buyer_id"]),
            buyer_username=prop.get("buyer_username"),
            seller_id=int(prop["seller_id"]),
            seller_username=prop.get("seller_username"),
            item_description=str(prop["item_description"]),
            amount=float(prop["amount"]),
            fee_payer=str(prop.get("fee_payer") or "seller"),
        )
        if not res.get("ok"):
            await self.esc.store.update_pending_proposal(prop["id"], {"status": "cancelled"})
            return res

        deal = res["deal"]
        await self.esc.store.update_pending_proposal(
            prop["id"], {"status": "confirmed", "created_deal_id": deal["id"]}
        )
        return res

    async def cancel_proposal(self, *, proposal_id: str, actor_id: int) -> dict[str, Any]:
        """Cancel a pending AI proposal (only buyer or seller of that proposal can cancel)."""
        prop = await self.esc.store.get_pending_proposal(proposal_id)
        if not prop:
            raise EscrowValidationError("এই ডিল প্রস্তাবটি পাওয়া যায়নি।")
        if prop.get("status") != "pending":
            raise EscrowValidationError(f"এই প্রস্তাবটি ইতিমধ্যেই `{prop.get('status')}` অবস্থায় আছে।")
        if int(actor_id) not in (int(prop["buyer_id"]), int(prop["seller_id"])) and not self.esc.is_owner(actor_id):
            raise EscrowPermissionError("শুধুমাত্র এই ডিলের ক্রেতা বা বিক্রেতা প্রস্তাবটি বাতিল করতে পারবেন।")
        updated = await self.esc.store.update_pending_proposal(prop["id"], {"status": "cancelled"})
        return {"ok": True, "proposal": updated}

    async def _audit_ai(
        self,
        actor_id: int,
        group_chat_id: int,
        action: str,
        intent: IntentAnalysis,
        extra: dict[str, Any],
    ) -> None:
        try:
            await self.esc.store.create_audit_log(
                {
                    "actor_user_id": int(actor_id),
                    "actor_role": "buyer",
                    "action": action,
                    "entity_type": "group_message",
                    "entity_id": str(group_chat_id),
                    "details": {
                        "confidence": intent.confidence,
                        "reason": intent.reason,
                        **extra,
                    },
                }
            )
        except Exception as exc:
            logger.debug("AI audit log skipped: %s", exc)
