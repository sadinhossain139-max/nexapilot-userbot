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

# Mention & amount extractors (Bangla / Banglish / English + BDT & USD detection)
_MENTION_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_]{3,31})")
_AMOUNT_RE = re.compile(
    r"(?:(?:৳|tk\.?|taka|bdt|টাকা)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)|"
    r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:৳|tk\.?|taka|takay|bdt|টাকা|টাকায়|টাকায়))",
    re.IGNORECASE,
)
_USD_AMOUNT_RE = re.compile(
    r"(?:(?:\$|usd|us\$|dollar|dollars|ডলার)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)|"
    r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:\$|usd|dollar|dollars|ডলার))",
    re.IGNORECASE,
)
_PRICE_LABEL_NUM_RE = re.compile(
    r"(?:price|dam|দাম|amount|rate|মুল্য|মূল্য)\s*(?:is|holo|হলো|হল|[:=\-])?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)\b",
    re.IGNORECASE,
)
_ITEM_LABEL_RE = re.compile(
    r"(?:item(?:\s+er)?\s*(?:nam|name)|product(?:\s*name)?|আইটেম(?:ের)?\s*নাম|name|nam|নাম)\s*(?:is|holo|হলো|[:=\-])?\s*([^,।\n]+?)(?=\s*(?:,|।|\band\b|\bprice\b|\bdam\b|দাম|৳|\$|\btk\b|\btaka\b|\bdollar\b|\busd\b|টাকা|$))",
    re.IGNORECASE,
)
_CLARIFY_LABEL_CUE_RE = re.compile(
    r"(?:\b(?:name|nam|item|price|dam|dollar|usd|taka|tk|bdt)\b|নাম|আইটেম|দাম|টাকা|ডলার|\$|৳)",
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
    reply_to_is_bot: bool = False
    recent_messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class IntentAnalysis:
    is_deal_intent: bool
    confidence: float
    reason: str
    item_description: str | None = None
    amount: float | None = None
    foreign_currency: tuple[str, float] | None = None
    fee_payer: str = "seller"
    mentioned_usernames: list[str] = field(default_factory=list)


@dataclass
class PendingDealDraft:
    draft_id: str
    group_chat_id: int
    proposer_id: int
    buyer_id: int
    buyer_username: str | None = None
    buyer_display_name: str | None = None
    seller_id: int | None = None
    seller_username: str | None = None
    seller_display_name: str | None = None
    item_description: str | None = None
    amount: float | None = None
    fee_payer: str = "seller"
    foreign_currency: tuple[str, float] | None = None
    proposal_id: str | None = None
    status: str = "clarifying"  # "clarifying" | "awaiting_confirm"
    created_ts: float = field(default_factory=time.monotonic)
    updated_ts: float = field(default_factory=time.monotonic)


@dataclass
class ParsedClarifyingAnswer:
    is_plausible: bool
    item_description: str | None = None
    bdt_amount: float | None = None
    foreign_currency: tuple[str, float] | None = None
    fee_payer: str | None = None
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


def _extract_foreign_currency(text: str) -> tuple[str, float] | None:
    """Detect USD / dollar amounts (e.g. '10$', '$10', '10 dollar', '10 USD', '১০ ডলার')."""
    norm = str(text or "").translate(_BN_DIGIT_MAP)
    m = _USD_AMOUNT_RE.search(norm)
    if not m:
        return None
    raw_num = (m.group(1) or m.group(2) or "").replace(",", "").strip()
    try:
        val = float(raw_num)
        return ("USD", val) if val > 0 else None
    except ValueError:
        return None


def _extract_amount(text: str, *, allow_labeled_plain_number: bool = False) -> float | None:
    """Extract BDT amount (never mistakes USD/dollar numbers for BDT)."""
    norm = str(text or "").translate(_BN_DIGIT_MAP)
    # Strip explicit USD amounts first so 'price 10$' is never misread as 10 BDT
    without_usd = _USD_AMOUNT_RE.sub(" ", norm)
    m = _AMOUNT_RE.search(without_usd)
    if m:
        raw_num = (m.group(1) or m.group(2) or "").replace(",", "").strip()
        try:
            val = float(raw_num)
            return val if val > 0 else None
        except ValueError:
            pass
    if allow_labeled_plain_number:
        ml = _PRICE_LABEL_NUM_RE.search(without_usd)
        if ml:
            try:
                val = float(ml.group(1).replace(",", "").strip())
                return val if val > 0 else None
            except ValueError:
                pass
    return None


def _extract_fee_payer(text: str) -> str:
    low = str(text or "").lower()
    if any(k in low for k in ("fee ami dibo", "ফি আমি দিব", "buyer fee", "ক্রেতা ফি", "buyer pays")):
        return "buyer"
    if any(k in low for k in ("split", "half half", "ভাগাভাগি", "অর্ধেক", "50/50")):
        return "split"
    return "seller"


def _extract_item_hint(text: str, reply_text: str = "") -> str | None:
    for src in (text, reply_text):
        s = str(src or "").strip()
        if not s:
            continue
        m_lbl = _ITEM_LABEL_RE.search(s)
        if m_lbl:
            cand = re.sub(r"[\s,।!?:\-]+$", "", m_lbl.group(1).strip())
            if len(cand) >= 2:
                return cand[:120]
    for src in (reply_text, text):
        s = str(src or "").strip()
        if not s:
            continue
        # Remove mentions, commands, BDT & USD amounts, and common boilerplate words
        cleaned = _MENTION_RE.sub("", s)
        cleaned = _USD_AMOUNT_RE.sub("", cleaned)
        cleaned = _AMOUNT_RE.sub("", cleaned)
        cleaned = _PRICE_LABEL_NUM_RE.sub("", cleaned)
        cleaned = re.sub(
            r"(?:\b(?:ami|deal|korbo|korte\s*chai|kinbo|nibo|admin|dorkar|lagbe|escrow|bhai|bro|pls|please|"
            r"ei|eta|item\s*ta|item|er|nam|name|price|dam|and|ar|theke|sathe|koren|sell|selling|hi|hello|hey)\b|"
            r"আমি|ডিল|করব|করবো|করতে\s*চাই|কিনব|কিনবো|নিব|নিবো|এডমিন|দরকার|লাগবে|এসক্রো|ভাই|"
            r"এই|এটা|আইটেমটা|আইটেম|নাম|দাম|আর|এবং|থেকে|সাথে|করেন|বিক্রি)",
            " ",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"[\s,।!?:\-]+", " ", cleaned).strip()
        if len(cleaned) >= 2 and not cleaned.isdigit():
            return cleaned[:120]
    return None


def parse_clarifying_answer(text: str, *, allow_bare_number: bool = False) -> ParsedClarifyingAnswer:
    """
    Parse natural clarifying answers for an active pending deal draft:
      - 'Name Test account, and price 10$'
      - 'item er nam test account, price 10 dollar'
      - 'test account, 10 dollar'
      - 'test item, dam 100 taka'
      - 'iPhone 20 and price 12000tk'
      - '1200' (when allow_bare_number=True and draft already awaits BDT amount)
    """
    raw = str(text or "").strip()
    if not raw or raw.startswith("/"):
        return ParsedClarifyingAnswer(is_plausible=False)

    norm = raw.translate(_BN_DIGIT_MAP)
    mentions = [m.lower() for m in _MENTION_RE.findall(raw) if m.lower() not in ("admin", "admins")]
    foreign = _extract_foreign_currency(norm)
    bdt = _extract_amount(norm, allow_labeled_plain_number=True)
    if bdt is None and allow_bare_number and foreign is None:
        m_bare = re.fullmatch(r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)", norm.strip())
        if m_bare:
            try:
                val = float(m_bare.group(1).replace(",", ""))
                if val > 0:
                    bdt = val
            except ValueError:
                pass

    item = _extract_item_hint(raw)
    fee_payer = _extract_fee_payer(raw) if any(
        k in raw.lower() for k in ("fee", "ফি", "split", "half", "ভাগাভাগি", "buyer")
    ) else None

    has_cue = bool(_CLARIFY_LABEL_CUE_RE.search(raw))
    is_plausible = bool(
        bdt is not None
        or foreign is not None
        or mentions
        or (has_cue and item is not None)
    )
    return ParsedClarifyingAnswer(
        is_plausible=is_plausible,
        item_description=item,
        bdt_amount=bdt,
        foreign_currency=foreign,
        fee_payer=fee_payer,
        mentioned_usernames=mentions,
    )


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

    amount = _extract_amount(raw, allow_labeled_plain_number=True)
    if amount is None and ctx.reply_to_text and not ctx.reply_to_is_bot:
        amount = _extract_amount(ctx.reply_to_text, allow_labeled_plain_number=True)
    foreign = _extract_foreign_currency(raw)
    if foreign is None and ctx.reply_to_text and not ctx.reply_to_is_bot:
        foreign = _extract_foreign_currency(ctx.reply_to_text)

    strong = bool(_STRONG_DEAL_INTENT_RE.search(raw))
    buy_cue = bool(_BUY_INTENT_RE.search(raw))
    has_reply_context = bool(
        ctx.reply_to_user_id
        and not ctx.reply_to_is_bot
        and ctx.sender_id
        and int(ctx.reply_to_user_id) != int(ctx.sender_id)
    )
    reply_looks_like_sale = bool(
        has_reply_context
        and ctx.reply_to_text
        and (_SALE_POST_RE.search(ctx.reply_to_text) or _extract_amount(ctx.reply_to_text) or _extract_foreign_currency(ctx.reply_to_text))
    )
    recent_has_sale = any(
        (m.get("user_id") != ctx.sender_id)
        and (
            _SALE_POST_RE.search(str(m.get("text") or ""))
            or _extract_amount(str(m.get("text") or "")) is not None
            or _extract_foreign_currency(str(m.get("text") or "")) is not None
        )
        for m in (ctx.recent_messages or [])[-6:]
    )

    confidence = 0.0
    reasons: list[str] = []
    if strong:
        confidence += 0.78
        reasons.append("explicit_deal_intent")
    elif buy_cue and (has_reply_context or seller_mentions or amount is not None or foreign is not None):
        confidence += 0.72
        reasons.append("buy_intent_with_context")
    elif buy_cue and recent_has_sale:
        confidence += 0.74
        reasons.append("buy_intent_with_recent_sale")
    elif buy_cue:
        confidence += 0.71
        reasons.append("standalone_buy_intent")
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
    if amount is not None or foreign is not None:
        confidence += 0.06
        reasons.append("amount_extracted")

    confidence = round(min(0.98, confidence), 2)
    item_hint = _extract_item_hint(raw, "" if ctx.reply_to_is_bot else ctx.reply_to_text)
    return IntentAnalysis(
        is_deal_intent=confidence >= 0.70,
        confidence=confidence,
        reason="+".join(reasons),
        item_description=item_hint,
        amount=amount,
        foreign_currency=foreign,
        fee_payer=_extract_fee_payer(raw),
        mentioned_usernames=seller_mentions,
    )


class EscrowAICoordinator:
    """
    AI-First Conversational Escrow Coordinator:
    - Natural Bangla/Banglish/English deal intent detection (context + confidence, never keyword-only).
    - Stateful clarifying-answer follow-up per group (buyer, seller, or proposer — never stalls!).
    - Infers buyer/seller/item/amount from conversation, reply, or @username (NEVER asks numeric IDs!).
    - Handles USD/dollar pricing cleanly by asking for BDT amount without inventing conversion rates.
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
        # Active clarifying / awaiting-confirm drafts per group_chat_id (TTL = PROPOSAL_TTL_MINUTES)
        self._active_drafts: dict[int, list[PendingDealDraft]] = {}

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

    # -----------------------------------------------------------------------
    # Active Draft / Pending Clarifying-Answer Management
    # -----------------------------------------------------------------------

    def _prune_expired_drafts(self, group_chat_id: int, now_ts: float | None = None) -> list[PendingDealDraft]:
        ts = now_ts if now_ts is not None else time.monotonic()
        ttl_sec = PROPOSAL_TTL_MINUTES * 60.0
        gid = int(group_chat_id)
        drafts = [d for d in self._active_drafts.get(gid, []) if (ts - d.updated_ts) <= ttl_sec]
        if drafts:
            self._active_drafts[gid] = drafts
        else:
            self._active_drafts.pop(gid, None)
        return drafts

    def _save_draft(self, draft: PendingDealDraft) -> PendingDealDraft:
        gid = int(draft.group_chat_id)
        draft.updated_ts = time.monotonic()
        drafts = self._prune_expired_drafts(gid, draft.updated_ts)
        # Replace existing draft with same id, or keep active list bounded
        drafts = [d for d in drafts if d.draft_id != draft.draft_id]
        drafts.append(draft)
        if len(drafts) > 10:
            drafts = drafts[-10:]
        self._active_drafts[gid] = drafts
        return draft

    def _remove_draft_by_proposal(self, group_chat_id: int, proposal_id: str) -> None:
        gid = int(group_chat_id)
        pid = str(proposal_id).strip().upper()
        drafts = self._active_drafts.get(gid, [])
        remaining = [d for d in drafts if str(d.proposal_id or "").upper() != pid]
        if remaining:
            self._active_drafts[gid] = remaining
        else:
            self._active_drafts.pop(gid, None)

    def _find_matching_drafts(self, ctx: GroupMessageContext) -> list[PendingDealDraft]:
        """Match active drafts in this group for proposer, buyer, or seller (with or without replying to bot)."""
        drafts = self._prune_expired_drafts(ctx.group_chat_id)
        if not drafts or ctx.sender_id is None:
            return []
        sid = int(ctx.sender_id)
        exact = [
            d
            for d in drafts
            if sid in (int(d.proposer_id), int(d.buyer_id))
            or (d.seller_id is not None and sid == int(d.seller_id))
        ]
        if exact:
            return exact
        # If user replied directly to the bot's clarifying question and a draft is waiting for a seller
        if ctx.reply_to_is_bot:
            open_seller = [d for d in drafts if d.seller_id is None and d.status == "clarifying"]
            if open_seller:
                return open_seller
        return []

    async def _finalize_or_update_proposal(
        self,
        *,
        draft: PendingDealDraft,
        actor_id: int,
        confidence: float,
        reason_code: str,
    ) -> dict[str, Any]:
        """Create or update the confirm-before-create pending proposal from a complete draft."""
        assert draft.seller_id is not None and draft.amount is not None
        if int(draft.buyer_id) == int(draft.seller_id):
            await self._audit_reason(
                actor_id,
                draft.group_chat_id,
                "clarify_same_party_blocked",
                confidence,
                {"draft_id": draft.draft_id},
            )
            return {
                "handled": True,
                "action": "clarify",
                "reason_code": "clarify_same_party_blocked",
                "confidence": confidence,
                "reply_text": "⚠️ ক্রেতা ও বিক্রেতা একই ব্যক্তি হতে পারবেন না। অনুগ্রহ করে অন্য পক্ষকে `@username` দিয়ে মেনশন করুন অথবা তার মেসেজে **Reply** করুন (আইডি নাম্বার লাগবে না)।",
            }

        # Mandatory Scammer Screening BEFORE proposing/updating deal
        scam_hits = []
        if self.esc.scammer_checker is not None:
            b_hits = await self.esc.scammer_checker(
                telegram_user_id=draft.buyer_id, username=draft.buyer_username
            )
            s_hits = await self.esc.scammer_checker(
                telegram_user_id=draft.seller_id, username=draft.seller_username
            )
            scam_hits = list(b_hits) + list(s_hits)
        if scam_hits:
            await self._audit_reason(
                actor_id,
                draft.group_chat_id,
                "ai_proposal_halted_scammer",
                confidence,
                {"seller_id": draft.seller_id, "draft_id": draft.draft_id},
            )
            return {
                "handled": True,
                "action": "scammer_halted",
                "scammer_alert": True,
                "reason_code": "ai_proposal_halted_scammer",
                "confidence": confidence,
                "reply_text": "🚨 স্ক্যামার অ্যালার্ট! এই ডিলের একজন পক্ষ Scammer Registry-তে আছেন। নিরাপত্তার স্বার্থে ডিলটি শুরু করা হলো না।",
            }

        item_desc = draft.item_description or "Escrow Item"
        breakdown = compute_fee_breakdown(
            draft.amount, fee_payer=draft.fee_payer, percent_above_threshold=self.esc.default_fee_percent
        )
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=PROPOSAL_TTL_MINUTES)).isoformat()

        is_update = False
        if draft.proposal_id:
            existing = await self.esc.store.get_pending_proposal(draft.proposal_id)
            if existing and existing.get("status") == "pending":
                is_update = True
                proposal = await self.esc.store.update_pending_proposal(
                    draft.proposal_id,
                    {
                        "seller_id": int(draft.seller_id),
                        "seller_username": (draft.seller_username or "").lstrip("@") or None,
                        "item_description": item_desc,
                        "amount": breakdown["amount"],
                        "fee_amount": breakdown["fee_amount"],
                        "fee_payer": breakdown["fee_payer"],
                        "buyer_total_payable": breakdown["buyer_total_payable"],
                        "seller_payout": breakdown["seller_payout"],
                        "reason": reason_code,
                        "expires_at": expires_at,
                    },
                ) or existing
                pid = draft.proposal_id
            else:
                draft.proposal_id = None

        if not is_update:
            pid = f"PRP-{secrets.token_hex(2).upper()}"
            proposal = await self.esc.store.create_pending_proposal(
                {
                    "id": pid,
                    "group_chat_id": int(draft.group_chat_id),
                    "buyer_id": int(draft.buyer_id),
                    "buyer_username": (draft.buyer_username or "").lstrip("@") or None,
                    "seller_id": int(draft.seller_id),
                    "seller_username": (draft.seller_username or "").lstrip("@") or None,
                    "item_description": item_desc,
                    "amount": breakdown["amount"],
                    "fee_amount": breakdown["fee_amount"],
                    "fee_payer": breakdown["fee_payer"],
                    "buyer_total_payable": breakdown["buyer_total_payable"],
                    "seller_payout": breakdown["seller_payout"],
                    "status": "pending",
                    "confidence": confidence,
                    "reason": reason_code,
                    "expires_at": expires_at,
                }
            )
            draft.proposal_id = pid

        draft.status = "awaiting_confirm"
        draft.foreign_currency = None
        self._save_draft(draft)

        def _party_label(uid: int | None, uname: str | None, dname: str | None) -> str:
            u = str(uname or "").strip().lstrip("@")
            d = str(dname or "").strip()
            if d and u and d.lower() != u.lower():
                return f"{d} (@{u})"
            return format_user_mention(uid, uname, dname)

        buyer_tag = _party_label(draft.buyer_id, draft.buyer_username, draft.buyer_display_name)
        seller_tag = _party_label(draft.seller_id, draft.seller_username, draft.seller_display_name)
        fee_payer_bn = {"buyer": "ক্রেতা", "seller": "বিক্রেতা", "split": "দুজন ভাগাভাগি"}[breakdown["fee_payer"]]
        amt_str = f"{breakdown['amount']:.0f}" if breakdown["amount"].is_integer() else f"{breakdown['amount']:.2f}"
        fee_str = f"{breakdown['fee_amount']:.0f}" if breakdown["fee_amount"].is_integer() else f"{breakdown['fee_amount']:.2f}"
        pay_str = (
            f"{breakdown['buyer_total_payable']:.0f}"
            if breakdown["buyer_total_payable"].is_integer()
            else f"{breakdown['buyer_total_payable']:.2f}"
        )

        header = "🔄 আপডেট করা ডিল কনফার্ম করুন:" if is_update else "🤝 ডিল কনফার্ম করুন:"
        fallback_summary = (
            f"{header}\n"
            f"ক্রেতা: {buyer_tag} | বিক্রেতা: {seller_tag}\n"
            f"আইটেম: {item_desc}\n"
            f"দাম: {amt_str} টাকা | ফি: {fee_str} টাকা ({fee_payer_bn}) | ক্রেতা দেবেন: {pay_str} টাকা\n"
            f"সব ঠিক থাকলে নিচে 'হ্যাঁ, ডিল শুরু করো' চাপুন।"
        )
        reply_text = await self.compose_ai_reply(
            event_kind="deal_proposal_updated" if is_update else "deal_proposal_confirm",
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

        final_code = "clarify_proposal_updated" if is_update else reason_code
        await self._audit_reason(
            actor_id,
            draft.group_chat_id,
            final_code,
            confidence,
            {"proposal_id": pid, "seller_id": draft.seller_id, "amount": breakdown["amount"]},
        )
        return {
            "handled": True,
            "action": "confirm_proposal",
            "updated": is_update,
            "reason_code": final_code,
            "confidence": confidence,
            "reason": final_code,
            "proposal": proposal,
            "reply_text": reply_text,
            "buttons": [
                {"text": "হ্যাঁ, ডিল শুরু করো", "callback_data": f"np:esc:prop:confirm:{pid}", "style": "success"},
                {"text": "না", "callback_data": f"np:esc:prop:cancel:{pid}", "style": "danger"},
            ],
        }

    async def _handle_clarifying_answer(
        self, ctx: GroupMessageContext, drafts: list[PendingDealDraft]
    ) -> dict[str, Any] | None:
        """
        Process a follow-up answer for an active clarifying draft or awaiting-confirm proposal.
        NEVER swallows greetings, identity questions, rules/fee/admin questions, or unrelated chatter!
        NEVER goes silent on any plausible item/price/seller answer from proposer, buyer, or seller!
        """
        assert ctx.sender_id is not None
        sid = int(ctx.sender_id)
        raw_txt = str(ctx.text or "").strip()
        low_txt = raw_txt.lower()

        # Never intercept greetings, identity questions, rules/fee/admin/moderation queries!
        _NON_DRAFT_INTENT_RE = re.compile(
            r"(?:^(?:hi|hey|hello|helo|salam|assalamu\s*alaikum|good\s*(?:morning|evening|night)|হাই|হ্যালো|সালাম)[!.,?\s]*$|"
            r"\b(?:tumi\s+ke|tomar\s+nam|who\s+are\s+you|what\s+is\s+your\s+name|rules?|fee\s+koto|owner\s+ke|"
            r"admin\s+kara|admin\s+list|tumi\s+ki\s+admin|ami\s+ki\s+admin|ban\s+maro|kick\s+koro|mute\s+dao|"
            r"warning\s+dao|mone\s+rakho)\b|"
            r"তুমি\s*কে|তোমার\s*নাম|নিয়ম|ফি\s*কত|মালিক\s*কে|এডমিন\s*কারা)",
            re.IGNORECASE,
        )
        if _NON_DRAFT_INTENT_RE.search(raw_txt):
            return None

        parsed = parse_clarifying_answer(
            raw_txt,
            allow_bare_number=any(d.status == "clarifying" and d.amount is None for d in drafts),
        )
        # If addressed to Nexa/bot and NOT a plausible item/price/seller answer, let group agent handle it!
        if not parsed.is_plausible and re.search(r"(?:^|\s)(?:nexa|nexapilot|agent|@nexapilotappbot|নেক্সা)\b", low_txt):
            return None

        # If not plausible AND not replying to the bot's question, let normal flow handle it (not a clarifying answer)
        if not parsed.is_plausible and not ctx.reply_to_is_bot:
            await self._audit_reason(
                sid,
                ctx.group_chat_id,
                "clarify_unmatched_ignored",
                0.20,
                {"active_drafts": len(drafts)},
            )
            return None

        # Multiple active drafts match -> ask ONE short disambiguating question instead of silence
        if len(drafts) > 1:
            choices = []
            for idx, d in enumerate(drafts[-3:], start=1):
                s_tag = format_user_mention(d.seller_id, d.seller_username, d.seller_display_name) if d.seller_id else "বিক্রেতা অনির্ধারিত"
                choices.append(f"{idx}) {d.item_description or 'আইটেম অনির্ধারিত'} ({s_tag})")
            await self._audit_reason(
                sid,
                ctx.group_chat_id,
                "clarify_disambiguate_multiple",
                0.80,
                {"matching_drafts": len(drafts)},
            )
            return {
                "handled": True,
                "action": "clarify_disambiguate",
                "reason_code": "clarify_disambiguate_multiple",
                "confidence": 0.80,
                "reply_text": (
                    "🤔 আপনার একাধিক অসম্পূর্ণ ডিল চলছে:\n"
                    + "\n".join(choices)
                    + "\nকোন ডিলের জন্য এই তথ্য দিলেন তা বিক্রেতাকে `@username` মেনশন করে বা তার মেসেজে Reply দিয়ে বলুন।"
                ),
            }

        draft = drafts[0]

        # If user explicitly answered in a way we couldn't extract any detail from (e.g. replied directly to bot)
        if not parsed.is_plausible and ctx.reply_to_is_bot:
            await self._audit_reason(
                sid,
                ctx.group_chat_id,
                "clarify_unparsed_answer",
                0.50,
                {"draft_id": draft.draft_id},
            )
            return {
                "handled": True,
                "action": "clarify",
                "reason_code": "clarify_unparsed_answer",
                "confidence": 0.50,
                "reply_text": (
                    "ℹ️ আইটেমের নাম আর টাকার পরিমাণ পরিষ্কার বোঝা যায়নি। "
                    "দয়া করে এভাবে লিখুন — যেমন: `iPhone 20, 12000 টাকা` (টাকায় দাম দেবেন)।"
                ),
            }

        # 1. Resolve seller mention if provided
        if parsed.mentioned_usernames:
            resolved, err_msg = await self.resolve_seller_by_username(
                group_chat_id=ctx.group_chat_id,
                username=parsed.mentioned_usernames[0],
                buyer_id=draft.buyer_id,
            )
            if err_msg:
                await self._audit_reason(
                    sid,
                    ctx.group_chat_id,
                    "clarify_seller_resolution_failed",
                    0.85,
                    {"draft_id": draft.draft_id},
                )
                return {
                    "handled": True,
                    "action": "clarify_seller",
                    "reason_code": "clarify_seller_resolution_failed",
                    "confidence": 0.85,
                    "reply_text": err_msg,
                }
            if resolved is not None:
                draft.seller_id = int(resolved.user_id)
                draft.seller_username = resolved.username
                draft.seller_display_name = resolved.display_name

        # 2. Merge item, fee_payer, BDT amount, or USD foreign currency
        if parsed.item_description:
            draft.item_description = parsed.item_description
        if parsed.fee_payer:
            draft.fee_payer = parsed.fee_payer
        if parsed.bdt_amount is not None:
            draft.amount = parsed.bdt_amount
            draft.foreign_currency = None
        elif parsed.foreign_currency is not None:
            draft.foreign_currency = parsed.foreign_currency

        self._save_draft(draft)

        buyer_tag = format_user_mention(draft.buyer_id, draft.buyer_username, draft.buyer_display_name)
        seller_tag = (
            format_user_mention(draft.seller_id, draft.seller_username, draft.seller_display_name)
            if draft.seller_id is not None
            else None
        )

        # 3. Dollar/USD price given without BDT amount -> NEVER invent exchange rate; ask clearly for BDT!
        if parsed.foreign_currency is not None and parsed.bdt_amount is None:
            cur_code, cur_val = parsed.foreign_currency
            cur_str = f"{cur_val:.0f}" if cur_val.is_integer() else f"{cur_val:.2f}"
            item_part = f" '{draft.item_description}'-এর" if draft.item_description else ""
            await self._audit_reason(
                sid,
                ctx.group_chat_id,
                "clarify_foreign_currency_bdt_needed",
                0.92,
                {"draft_id": draft.draft_id, "currency": cur_code, "foreign_amount": cur_val},
            )
            return {
                "handled": True,
                "action": "clarify_currency",
                "reason_code": "clarify_foreign_currency_bdt_needed",
                "confidence": 0.92,
                "reply_text": (
                    f"💵 আপনি{item_part} দাম ${cur_str} ({cur_code}) বলেছেন। "
                    f"আমাদের Escrow হিসাব ও ফি শুধুমাত্র টাকায় (BDT) হয়, তাই আমরা নিজে থেকে ডলার রেট হিসাব করি না। "
                    f"অনুগ্রহ করে কত টাকা (BDT)-এ ডিল হবে তা লিখুন (যেমন: ১২০০ টাকা)।"
                ),
            }

        # 4. Check still-missing seller or BDT amount
        if draft.seller_id is None:
            await self._audit_reason(
                sid, ctx.group_chat_id, "clarify_still_missing_seller", 0.85, {"draft_id": draft.draft_id}
            )
            return {
                "handled": True,
                "action": "clarify",
                "reason_code": "clarify_still_missing_seller",
                "confidence": 0.85,
                "reply_text": (
                    f"👍 {buyer_tag}, তথ্য পেয়েছি। এখন শুধু বিক্রেতাকে `@username` দিয়ে মেনশন করুন "
                    f"অথবা বিক্রেতার মেসেজে **Reply** করে বলুন (আইডি নাম্বার লাগবে না)।"
                ),
            }

        if draft.amount is None or draft.amount <= 0:
            item_note = f" (আইটেম: {draft.item_description})" if draft.item_description else ""
            await self._audit_reason(
                sid, ctx.group_chat_id, "clarify_still_missing_amount", 0.85, {"draft_id": draft.draft_id}
            )
            return {
                "handled": True,
                "action": "clarify",
                "reason_code": "clarify_still_missing_amount",
                "confidence": 0.85,
                "reply_text": (
                    f"👍 {buyer_tag} ও {seller_tag}{item_note}: এখন শুধু কত টাকা (BDT) ডিল হবে তা লিখুন (যেমন: ১৫০০ টাকা)।"
                ),
            }

        # 5. All details ready -> create or update confirm-before-create card!
        return await self._finalize_or_update_proposal(
            draft=draft,
            actor_id=sid,
            confidence=0.94,
            reason_code="clarify_accepted_proposal_created",
        )

    async def handle_group_message(self, ctx: GroupMessageContext) -> dict[str, Any]:
        """
        Main AI-first entry point for natural group messages (non-slash).
        Returns:
          {handled, action, reply_text, proposal?, buttons?, scammer_alert?, anonymous_blocked?, reason_code?}
        """
        # 0. Group-only invariant
        if int(ctx.group_chat_id) >= 0:
            return {
                "handled": True,
                "action": "dm_refused",
                "reason_code": "dm_refused",
                "reply_text": "🚫 Escrow ডিল ও টাকা-পয়সার কথা বটের ইনবক্সে হয় না। অনুগ্রহ করে টেলিগ্রাম গ্রুপে গিয়ে বলুন।",
            }

        # 1. Anonymous admin check (blocks BOTH initial deal intent AND clarifying answers!)
        if is_anonymous_admin_actor(
            user_id=ctx.sender_id,
            sender_chat_id=ctx.sender_chat_id,
            chat_id=ctx.group_chat_id,
            username=ctx.sender_username,
        ):
            intent_probe = detect_deal_intent(ctx)
            has_active = bool(self._prune_expired_drafts(ctx.group_chat_id))
            clarify_probe = parse_clarifying_answer(ctx.text, allow_bare_number=has_active)
            if intent_probe.is_deal_intent or (has_active and (clarify_probe.is_plausible or ctx.reply_to_is_bot)):
                anon = await self.check_and_warn_anonymous_admin(
                    chat_id=ctx.group_chat_id,
                    user_id=ctx.sender_id,
                    sender_chat_id=ctx.sender_chat_id,
                    username=ctx.sender_username,
                    attempted_action="ai_clarify_or_deal_intent",
                )
                return {
                    "handled": True,
                    "action": "anonymous_blocked",
                    "anonymous_blocked": True,
                    "reason_code": "anonymous_admin_blocked",
                    "reply_text": anon["warning_text"],
                }
            return {"handled": False, "action": "silent", "reply_text": ""}

        # 2. Check active pending clarifying drafts / awaiting-confirm proposals FIRST!
        matching_drafts = self._find_matching_drafts(ctx)
        if matching_drafts:
            intent_check = detect_deal_intent(ctx)
            # Only start a brand-new draft if user explicitly initiates a new deal with a different @mention;
            # otherwise treat plausible follow-ups (including repeated/changed answers) as clarifying updates!
            if not (intent_check.is_deal_intent and intent_check.mentioned_usernames):
                clar_res = await self._handle_clarifying_answer(ctx, matching_drafts)
                if clar_res is not None:
                    return clar_res

        # 3. Fresh natural deal intent detection
        intent = detect_deal_intent(ctx)
        if not intent.is_deal_intent:
            return {
                "handled": False,
                "action": "silent",
                "confidence": intent.confidence,
                "reason": intent.reason,
                "reply_text": "",
            }

        buyer_id = int(ctx.sender_id)  # safe: anonymous check passed above
        buyer_tag = format_user_mention(buyer_id, ctx.sender_username, ctx.sender_display_name)

        # 4. Infer Seller (Priority: @mention -> reply_to non-bot author -> recent sale post author)
        seller: ResolvedMember | None = None
        if intent.mentioned_usernames:
            resolved, err_msg = await self.resolve_seller_by_username(
                group_chat_id=ctx.group_chat_id,
                username=intent.mentioned_usernames[0],
                buyer_id=buyer_id,
            )
            if err_msg:
                await self._audit_ai(buyer_id, ctx.group_chat_id, "seller_resolution_failed", intent, {"error": err_msg})
                return {
                    "handled": True,
                    "action": "clarify_seller",
                    "reason_code": "seller_resolution_failed",
                    "confidence": intent.confidence,
                    "reply_text": err_msg,
                }
            seller = resolved
        elif ctx.reply_to_user_id and not ctx.reply_to_is_bot:
            if int(ctx.reply_to_user_id) == buyer_id:
                await self._audit_ai(buyer_id, ctx.group_chat_id, "clarify_same_party_blocked", intent, {})
                return {
                    "handled": True,
                    "action": "clarify",
                    "reason_code": "clarify_same_party_blocked",
                    "confidence": intent.confidence,
                    "reply_text": (
                        f"⚠️ {buyer_tag}, আপনি নিজের মেসেজেই রিপ্লাই দিয়েছেন — নিজের সাথে নিজে ডিল করা যাবে না। "
                        f"অনুগ্রহ করে বিক্রেতাকে `@username` দিয়ে মেনশন করুন অথবা বিক্রেতার মেসেজে **Reply** করুন।"
                    ),
                }
            seller = ResolvedMember(
                user_id=int(ctx.reply_to_user_id),
                username=ctx.reply_to_username,
                display_name=ctx.reply_to_display_name,
                is_member=True,
            )
        else:
            sale_candidates: list[dict[str, Any]] = []
            for m in reversed(ctx.recent_messages[-6:]):
                m_uid = m.get("user_id")
                m_txt = str(m.get("text") or "")
                if m_uid and int(m_uid) != buyer_id and (
                    _SALE_POST_RE.search(m_txt) or _extract_amount(m_txt) or _extract_foreign_currency(m_txt)
                ):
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
                    intent.amount = _extract_amount(str(only.get("text") or ""), allow_labeled_plain_number=True)
                if intent.foreign_currency is None:
                    intent.foreign_currency = _extract_foreign_currency(str(only.get("text") or ""))
                if not intent.item_description:
                    intent.item_description = _extract_item_hint(str(only.get("text") or ""))

        # Guard: buyer and seller can NEVER be the same numeric user ID
        if seller is not None and int(seller.user_id) == buyer_id:
            await self._audit_ai(buyer_id, ctx.group_chat_id, "clarify_same_party_blocked", intent, {})
            return {
                "handled": True,
                "action": "clarify",
                "reason_code": "clarify_same_party_blocked",
                "confidence": intent.confidence,
                "reply_text": (
                    f"⚠️ {buyer_tag}, ক্রেতা ও বিক্রেতা একই ব্যক্তি হতে পারবেন না। "
                    f"অনুগ্রহ করে বিক্রেতাকে `@username` দিয়ে মেনশন করুন অথবা বিক্রেতার মেসেজে **Reply** করুন।"
                ),
            }

        draft = PendingDealDraft(
            draft_id=f"DRF-{secrets.token_hex(2).upper()}",
            group_chat_id=int(ctx.group_chat_id),
            proposer_id=buyer_id,
            buyer_id=buyer_id,
            buyer_username=ctx.sender_username,
            buyer_display_name=ctx.sender_display_name,
            seller_id=int(seller.user_id) if seller is not None else None,
            seller_username=seller.username if seller is not None else None,
            seller_display_name=seller.display_name if seller is not None else None,
            item_description=intent.item_description,
            amount=intent.amount,
            fee_payer=intent.fee_payer,
            foreign_currency=intent.foreign_currency,
            status="clarifying",
        )

        # 5. If seller, BDT amount, or currency needs clarification -> SAVE DRAFT and ask ONE short Bengali question!
        if seller is None:
            self._save_draft(draft)
            fallback = (
                f"👋 {buyer_tag}, কার সাথে ডিল করবেন এবং কত টাকার আইটেম? "
                f"অনুগ্রহ করে বিক্রেতাকে `@username` দিয়ে মেনশন করুন অথবা বিক্রেতার মেসেজে **Reply** করে টাকার পরিমাণ বলুন।"
            )
            await self._audit_ai(buyer_id, ctx.group_chat_id, "clarify_seller_needed", intent, {"draft_id": draft.draft_id})
            return {
                "handled": True,
                "action": "clarify",
                "reason_code": "clarify_seller_needed",
                "confidence": intent.confidence,
                "reply_text": fallback,
            }

        if intent.foreign_currency is not None and intent.amount is None:
            self._save_draft(draft)
            cur_code, cur_val = intent.foreign_currency
            cur_str = f"{cur_val:.0f}" if cur_val.is_integer() else f"{cur_val:.2f}"
            item_part = f" '{draft.item_description}'-এর" if draft.item_description else ""
            await self._audit_ai(
                buyer_id,
                ctx.group_chat_id,
                "clarify_foreign_currency_bdt_needed",
                intent,
                {"draft_id": draft.draft_id, "currency": cur_code, "foreign_amount": cur_val},
            )
            return {
                "handled": True,
                "action": "clarify_currency",
                "reason_code": "clarify_foreign_currency_bdt_needed",
                "confidence": intent.confidence,
                "reply_text": (
                    f"💵 আপনি{item_part} দাম ${cur_str} ({cur_code}) বলেছেন। "
                    f"আমাদের Escrow হিসাব টাকায় (BDT) হয়, তাই অনুগ্রহ করে কত টাকা (BDT)-এ ডিল হবে তা লিখুন (যেমন: ১২০০ টাকা)।"
                ),
            }

        if intent.amount is None or intent.amount <= 0:
            self._save_draft(draft)
            seller_tag = format_user_mention(seller.user_id, seller.username, seller.display_name)
            fallback = (
                f"👍 {buyer_tag} ও {seller_tag}-এর ডিল শুরু করতে আইটেমের নাম আর কত টাকা (যেমন: ১৫০০ টাকা) তা একটু বলুন।"
            )
            await self._audit_ai(
                buyer_id,
                ctx.group_chat_id,
                "clarify_amount_needed",
                intent,
                {"seller_id": seller.user_id, "draft_id": draft.draft_id},
            )
            return {
                "handled": True,
                "action": "clarify",
                "reason_code": "clarify_amount_needed",
                "confidence": intent.confidence,
                "reply_text": fallback,
            }

        # 6. All details present immediately -> create confirm-before-create proposal!
        return await self._finalize_or_update_proposal(
            draft=draft,
            actor_id=buyer_id,
            confidence=intent.confidence,
            reason_code="ai_deal_proposal_created",
        )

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
            self._remove_draft_by_proposal(int(prop["group_chat_id"]), prop["id"])
            return res

        deal = res["deal"]
        await self.esc.store.update_pending_proposal(
            prop["id"], {"status": "confirmed", "created_deal_id": deal["id"]}
        )
        self._remove_draft_by_proposal(int(prop["group_chat_id"]), prop["id"])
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
        self._remove_draft_by_proposal(int(prop["group_chat_id"]), prop["id"])
        return {"ok": True, "proposal": updated}

    async def _audit_reason(
        self,
        actor_id: int,
        group_chat_id: int,
        reason_code: str,
        confidence: float,
        extra: dict[str, Any],
    ) -> None:
        logger.info(
            "[ESCROW_AI] group=%s actor=%s reason_code=%s conf=%.2f extra=%s",
            group_chat_id,
            actor_id,
            reason_code,
            confidence,
            extra,
        )
        try:
            await self.esc.store.create_audit_log(
                {
                    "actor_user_id": int(actor_id),
                    "actor_role": "participant",
                    "action": reason_code,
                    "entity_type": "group_message",
                    "entity_id": str(group_chat_id),
                    "details": {
                        "reason_code": reason_code,
                        "confidence": confidence,
                        **extra,
                    },
                }
            )
        except Exception as exc:
            logger.debug("AI audit log skipped: %s", exc)

    async def _audit_ai(
        self,
        actor_id: int,
        group_chat_id: int,
        action: str,
        intent: IntentAnalysis,
        extra: dict[str, Any],
    ) -> None:
        await self._audit_reason(
            actor_id,
            group_chat_id,
            action,
            intent.confidence,
            {"intent_reason": intent.reason, **extra},
        )
