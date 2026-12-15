from __future__ import annotations

import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from admin_notifications import AdminNotificationService, mask_wallets_in_text
from escrow_ai_coordinator import is_anonymous_admin_actor
from escrow_service import (
    DEFAULT_FEE_PERCENT,
    FLAT_FEE_AMOUNT_BDT,
    FLAT_FEE_THRESHOLD_BDT,
    EscrowService,
    calculate_escrow_fee,
    format_user_mention,
    mask_bd_wallet,
    normalize_bd_wallet,
)
from group_moderation import GroupModerationService

logger = logging.getLogger("nexapilot.group_agent")

_BN_SCRIPT_RE = re.compile(r"[\u0980-\u09FF]")
_BN_DIGIT_MAP = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

_BANGLISH_CUE_RE = re.compile(
    r"\b(?:kivabe|koto|korbo|korle|korte|koren|kore|tumi|tomar|ami|amra|apni|ei|eta|ekhan|ekhane|"
    r"holo|hobe|na|nishedh|bolba|bolo|mone\s+rakho|sudhu|onno|bhai|bro|taka|takay|takar|tk|dam|"
    r"dorkar|lagbe|pathaisi|pathai|kemon|aso|achen|parba|paro|ki\s+ki|gula|por|rat|din|diba|dite|"
    r"kara|ke|eke|oke|maro|dao|soriye|banao|rakho|tule|loktake|ghonta|bondho|pele|pawa|jabe|amar)\b",
    re.IGNORECASE,
)

_AGENT_NAME_RE = re.compile(
    r"(?:^|[\s,।!?])(?:nexa|nexapilot|agent|নেক্সা|নেক্সাপাইলট|এজেন্ট)(?:$|[\s,।!?:;])",
    re.IGNORECASE,
)

# Proactive question cues (ONLY when clearly asking about group rules / fee / escrow how-to / admins / availability)
_QUESTION_CUE_RE = re.compile(
    r"(?:\?|\b(?:kivabe|koto|ki|kara|ke|what|how|who|can\s+i|where|when|rules?|fee|charge|commission|"
    r"pawa\s+jabe|available|watchlist)\b|কিভাবে|কত|কী|কি|কারা|কে|নিয়ম|ফি|পাওয়া\s*যাবে|পাওয়া\s*যাবে)",
    re.IGNORECASE,
)
_GROUP_HELP_TOPIC_RE = re.compile(
    r"(?:\b(?:deal|escrow|fee|charge|commission|rules?|rule|inbox\s+deal|scam\s+check|admin\s+list|owner|admins?)\b|"
    r"ডিল|এসক্রো|ফি|নিয়ম|রুলস|ইনবক্স|এডমিন|অ্যাডমিন|মালিক)",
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
    r"(?:\b(?:tumi\s+ke|tomar\s+nam\s+ki|apnar\s+nam\s+ki|who\s+are\s+you|what\s+is\s+your\s+name|"
    r"what\s+can\s+you\s+do|ki\s+ki\s+korte\s+paro|introduce\s+yourself)\b|"
    r"তুমি\s*কে|আপনি\s*কে|তোমার\s*নাম\s*কি|তোমার\s*নাম\s*কী|আপনার\s*নাম\s*কি|কী\s*কী\s*করতে\s*পার)",
    re.IGNORECASE,
)
_INBOX_QUESTION_RE = re.compile(
    r"(?:\b(?:inbox|dm)\b|ইনবক্স|ডিএম)",
    re.IGNORECASE,
)

# Admin / Owner Discovery Queries
_ADMIN_ROLE_QUERY_RE = re.compile(
    r"(?:\b(?:group\s+er\s+owner\s+ke|owner\s+ke|admin\s+kara|admins?\s+kara|admin\s+list(?:\s+bolo)?|"
    r"admin\s+koto\s*jon|who\s+(?:is|are)\s+(?:the\s+)?(?:group\s+)?(?:owner|admins?)|list\s+admins?|"
    r"tumi\s+ki\s+admin|are\s+you\s+(?:an?\s+)?admin|ami\s+ki\s+admin|am\s+i\s+(?:an?\s+)?admin)\b|"
    r"(?:গ্রুপের\s*)?(?:মালিক|ওনার)\s*কে|এডমিন\s*কারা|অ্যাডমিন\s*কারা|এডমিন\s*লিস্ট|"
    r"তুমি\s*কি\s*(?:এডমিন|অ্যাডমিন)|আমি\s*কি\s*(?:এডমিন|অ্যাডমিন))",
    re.IGNORECASE,
)

# Owner-Master Natural-Language Admin Management (including Bengali "একে এডমিন দাওতো" / "থেকে অ্যাডমিন দাও")
_ADMIN_ADD_RE = re.compile(
    r"(?:\b(?:escrow\s+admin\s+(?:hisebe\s+)?(?:add|banao|kor[eo]|register)|add\s+(?:@\w+\s+)?as\s+escrow\s+admin|"
    r"make\s+(?:@\w+\s+)?(?:escrow\s+)?admin|escrow\s+admin\s+add|admin\s+dao(?:to)?|admin\s+banao)\b|"
    r"(?:এসক্রো\s*)?(?:এডমিন|অ্যাডমিন)\s*(?:হিসেবে\s*)?(?:অ্যাড|যুক্ত|বানাও|দাও(?:তো|ত)?))",
    re.IGNORECASE,
)
_ADMIN_REMOVE_RE = re.compile(
    r"(?:\b(?:admin\s+theke\s+(?:soriye|remove|bad|baad)|remove\s+(?:@\w+\s+)?(?:from\s+)?(?:escrow\s+)?admin|"
    r"escrow\s+admin\s+theke\s+(?:soriye|remove|bad))\b|(?:এডমিন|অ্যাডমিন)\s*থেকে\s*(?:সরিয়ে|রিমুভ|বাদ))",
    re.IGNORECASE,
)
_ADMIN_LIMIT_RE = re.compile(
    r"(?:\b(?:admin\s+er\s+limit|limit\s+[0-9০-৯]+|set\s+(?:@\w+\s+)?limit)\b|লিমিট\s*[0-9০-৯]+)",
    re.IGNORECASE,
)
_ADMIN_STATUS_RE = re.compile(
    r"(?:\b(?:admin\s+ke\s+.*?(?:inactive|active|offline|online)|(?:inactive|active|offline|online)\s+rakho|"
    r"(?:deactivate|activate)\s+(?:@\w+|admin))\b|ইনঅ্যাক্টিভ|অ্যাক্টিভ\s*রাখো|অফলাইন\s*রাখো)",
    re.IGNORECASE,
)

# Natural-Language Moderation Intents
_MOD_UNBAN_RE = re.compile(r"(?:\b(?:unban|ban\s+tule\s+dao|ban\s+kholo)\b|ব্যান\s*(?:তোলো|খোলো)|আনব্যান)", re.IGNORECASE)
_MOD_UNMUTE_RE = re.compile(r"(?:\b(?:unmute|mute\s+tule\s+dao|mute\s+kholo)\b|মিউট\s*(?:তোলো|খোলো)|আনমিউট)", re.IGNORECASE)
_MOD_BAN_RE = re.compile(r"(?:\b(?:ban\s+maro|ban\s+koro|ban\s+dao|ban\s+@\w+|ban\s+him|ban\s+her|ban\s+this)\b|ব্যান\s*(?:মারো|করো|দাও))", re.IGNORECASE)
_MOD_KICK_RE = re.compile(r"(?:\b(?:kick\s+koro|kick\s+maro|kick\s+dao|kick\s+@\w+|kick\s+him|kick\s+her|ber\s+kore\s+dao)\b|কিক\s*(?:করো|মারো|দাও)|বের\s*করে\s*দাও)", re.IGNORECASE)
_MOD_MUTE_RE = re.compile(r"(?:\b(?:mute\s+dao|mute\s+koro|mute\s+@\w+|mute\s+him|mute\s+her|chup\s+korao)\b|মিউট\s*(?:দাও|করো))", re.IGNORECASE)
_MOD_WARN_RE = re.compile(r"(?:\b(?:warning\s+dao|warn\s+dao|warn\s+koro|warn\s+@\w+|warn\s+him|warn\s+her)\b|ওয়ার্নিং\s*(?:দাও|করো)|সতর্ক\s*করো)", re.IGNORECASE)
_MOD_DELETE_RE = re.compile(r"(?:\b(?:delete\s+(?:this\s+)?message|ei\s+message\s+ta\s+delete|message\s+ta\s+delete|del\s+koro)\b|মেসেজ(?:টা)?\s*ডিলিট\s*করো)", re.IGNORECASE)

# Buy-Request / Watchlist / Availability Intents
_WATCHLIST_VIEW_RE = re.compile(
    r"(?:\b(?:amar\s+watchlist|my\s+watchlist|show\s+watchlist|watchlist\s+bolo)\b|আমার\s*ওয়াচলিস্ট|ওয়াচলিস্ট\s*দেখাও)",
    re.IGNORECASE,
)
_WATCHLIST_CANCEL_RE = re.compile(
    r"(?:\b(?:watch(?:list)?\s+(?:bondho|cancel|off|remove|stop)|cancel\s+.+?\s+watch|stop\s+watching)\b|"
    r"ওয়াচলিস্ট\s*(?:বন্ধ|বাতিল)|মেনশন\s*বন্ধ)",
    re.IGNORECASE,
)
_WATCHLIST_CREATE_RE = re.compile(
    r"(?:\b(?:mention\s+kor(?:io|o|ben|ba)|notify\s+me\s+if|pele\s+(?:amake\s+)?(?:mention|janaiyo|inbox|bolio)|"
    r"jodi\s+pao\s+(?:amake\s+)?(?:inbox|mention|janaiyo)|watch\s+for)\b|"
    r"(?:বিক্রি\s*করতে\s*চাই|বিক্রি\s*করে|পাও|পেলে).{0,40}(?:মেনশন|জানাইও|ইনবক্স\s*করে\s*দিও|খবর\s*দিও)|"
    r"আমাকে\s*(?:একটু\s*)?মেনশন\s*করিও)",
    re.IGNORECASE,
)
_AVAILABILITY_ASK_RE = re.compile(
    r"(?:\b(?:pawa\s+jabe|is\s+there\s+any\s+.+?\s+available|kono\s+.+?\s+ache\s+ki\s+sell)\b|"
    r"(?:এখানে\s*কি\s*)?(?:কোন|কোনো)\s+.+?\s*(?:পাওয়া|পাওয়া)\s*যাবে)",
    re.IGNORECASE,
)
_SALE_LISTING_RE = re.compile(
    r"(?:\b(?:sell\s+korbo|for\s+sale|selling|bikri\s+korbo|available\s+for\s+sale)\b|বিক্রি\s*করব|সেল\s*করব)",
    re.IGNORECASE,
)

_MENTION_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_]{3,31})")
_BD_WALLET_EXTRACT_RE = re.compile(r"\b(01[3-9]\d{8})\b")
_DURATION_RE = re.compile(
    r"([0-9]+)\s*(?:(min(?:ute)?s?|m|মিনিট)|(hour?s?|hr?s?|ghonta|ঘণ্টা|ঘন্টা)|(days?|din|দিন))",
    re.IGNORECASE,
)

# Internal field names that must NEVER appear in user-facing text
_INTERNAL_FIELD_RE = re.compile(
    r"\b(?:online_escrow_admins_count|structured_rules|rules_version|telegram_owner_id|"
    r"bot_permissions|knowledge_faq|group_chat_id|escrow_enabled|admins_synced_at|memory_summary)\b",
    re.IGNORECASE,
)

# Rule instruction prefix stripper (e.g. "mone rakho", "ekhan theke", "rule holo")
_RULE_PREFIX_STRIP_RE = re.compile(
    r"^\s*(?:"
    r"mone\s+rakho(?:\s+je)?|"
    r"মনে\s*রাখো(?:\s*যে)?|মনে\s*রাখবে(?:\s*যে)?|"
    r"ekhan\s+theke|এখন\s*থেকে|"
    r"(?:ei\s+group\s+er\s+)?rules?\s+holo|"
    r"(?:এই\s*গ্রুপের\s*)?নিয়ম\s*(?:হলো|হল)|"
    r"(?:set|add|new|update|change)\s+rule(?:s)?|"
    r"নতুন\s*নিয়ম"
    r")[\s,:;\-–—]*",
    re.IGNORECASE,
)

# Truncated tail detector (e.g., ending with "২৮০ BD" or trailing semicolon/comma/colon)
_TRUNCATED_TAIL_RE = re.compile(r"(?:\bBD$|[;,:—\-]$|\.\.\.$)", re.IGNORECASE)

_WATCH_STOPWORDS = frozenset(
    {
        "ami", "amake", "amar", "ektu", "jodi", "keu", "kono", "ei", "eta", "pao", "pele", "inbox",
        "kore", "dio", "diyo", "korio", "koro", "mention", "bikri", "korte", "chai", "kinbo", "kinte",
        "taka", "tk", "bdt", "the", "any", "for", "me", "if", "you", "get", "available", "please",
        "যদি", "কেউ", "কোন", "কোনো", "এই", "পাও", "পেলে", "আমাকে", "একটু", "মেনশন", "করিও",
        "ইনবক্স", "করে", "দিও", "বিক্রি", "করতে", "চাই", "আমি", "কিনতে", "এখানে", "কি", "পাওয়া", "পাওয়া", "যাবে",
    }
)


def parse_moderation_duration(text: str) -> tuple[int | None, str]:
    """Parse mute duration from Bangla/Banglish/English text -> (seconds, human_label)."""
    norm = str(text or "").translate(_BN_DIGIT_MAP)
    m = _DURATION_RE.search(norm)
    if not m:
        return None, ""
    val = int(m.group(1))
    if val <= 0:
        return None, ""
    if m.group(2):
        return val * 60, f"{val} min"
    if m.group(3):
        return val * 3600, f"{val} hour(s)"
    if m.group(4):
        return val * 86400, f"{val} day(s)"
    return None, ""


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


def clean_rule_instruction(text: str, bot_username: str = "") -> str:
    """Strip agent addressing AND instruction prefixes ('mone rakho', 'rule holo', etc.) to save clean rule text."""
    s = _strip_agent_addressing(text, bot_username)
    # Apply prefix stripping up to twice (e.g. "mone rakho, ei group er rule holo ...")
    for _ in range(2):
        nxt = _RULE_PREFIX_STRIP_RE.sub("", s).strip()
        if nxt == s:
            break
        s = nxt
    return s.strip(" ,:;-–—")


def sanitize_user_reply(text: str) -> str:
    """
    Telegram-safe post-processor for every user-facing reply:
    - Removes literal **bold** / __italic__ / ``` markdown artifacts while preserving masked wallet asterisks (********678).
    - Masks any 11-digit BD mobile wallet number (last 3 digits only).
    - Collapses excessive blank lines.
    """
    if not text:
        return ""
    s = str(text)
    s = s.replace("```", "")
    s = re.sub(r"\*\*([^\*\n]+?)\*\*", r"\1", s)
    s = re.sub(r"__([^_\n]+?)__", r"\1", s)
    s = mask_wallets_in_text(s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def is_reply_truncated_or_leaked(text: str) -> bool:
    """Detect mid-sentence truncation, incomplete currency ('BD'), or internal field name leaks."""
    s = str(text or "").strip()
    if not s:
        return True
    if _INTERNAL_FIELD_RE.search(s):
        return True
    if _TRUNCATED_TAIL_RE.search(s):
        return True
    return False


def _format_money(val: float) -> str:
    return f"{val:.0f}" if float(val).is_integer() else f"{val:.2f}"


def _extract_watch_keywords_and_budget(text: str) -> tuple[list[str], float | None]:
    norm = str(text or "").translate(_BN_DIGIT_MAP)
    budget: float | None = None
    m_amt = re.search(r"\b([0-9][0-9,]{2,7})\b", norm)
    if m_amt:
        try:
            v = float(m_amt.group(1).replace(",", ""))
            if v >= 100:
                budget = v
        except ValueError:
            pass
    cleaned = _MENTION_RE.sub(" ", norm)
    cleaned = re.sub(r"[0-9,৳$?!।:;\"'()\[\]{}\-]", " ", cleaned)
    tokens = [t.strip().lower() for t in cleaned.split() if len(t.strip()) >= 2]
    kws: list[str] = []
    for t in tokens:
        if t in _WATCH_STOPWORDS:
            continue
        if t not in kws:
            kws.append(t)
    # Normalize common Bangla/English brand aliases for better cross-script matching
    aliases = {"রেডমি": "redmi", "আইফোন": "iphone", "স্যামসাং": "samsung", "মোবাইল": "mobile", "ফোন": "phone"}
    expanded = list(kws)
    for k in kws:
        if k in aliases and aliases[k] not in expanded:
            expanded.append(aliases[k])
    return expanded[:8], budget


def _format_admin_label(admin_entry: dict[str, Any]) -> str:
    uname = str(admin_entry.get("username") or "").strip().lstrip("@")
    dname = str(admin_entry.get("display_name") or "").strip()
    title = str(admin_entry.get("custom_title") or "").strip()
    base = f"{dname} (@{uname})" if (dname and uname and dname.lower() != uname.lower()) else (f"@{uname}" if uname else (dname or "Admin"))
    if title:
        return f"{base} [{title}]"
    return base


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
    reply_to_user_id: int | None = None
    reply_to_username: str | None = None
    reply_to_display_name: str | None = None
    reply_to_message_id: int | None = None
    message_id: int | None = None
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
    - 7-layer master prompt with strict context budget, incremental memory summary & 413 retry.
    - Automatically discovers & syncs each group's Telegram Owner (Master), Admins, and Bot Permissions.
    - Buy-sell escrow medium identity tailored to THIS group's real name & language.
    - Group Owner (Master) can manage Escrow Admins & rules in natural language (masked wallets + DM alerts).
    - Verified Telegram Owner/Admins can run natural-language moderation (ban/kick/mute/warn/unmute/unban/delete)
      with hierarchy protection, bot-permission checks, audit logs, and admin DM notifications.
    - Per-group Buy-Request / Watchlist & availability answers (never invents listings, deduped mentions).
    """

    def __init__(
        self,
        *,
        escrow_service: EscrowService,
        moderation_service: GroupModerationService,
        proxy_pool: Any = None,
        bot_username: str = "NexaPilotAppBot",
        bot_user_id: int | None = None,
        admin_fetcher: Callable[[int], Awaitable[list[dict[str, Any]]]] | None = None,
        member_resolver: Callable[[int, str], Awaitable[Any]] | None = None,
        notifier: AdminNotificationService | None = None,
        user_cooldown_sec: float = 2.5,
        group_max_per_minute: int = 12,
        cache_ttl_sec: float = 60.0,
        admin_sync_ttl_sec: float = 120.0,
        max_prompt_chars: int = 4400,
        max_history_messages: int = 12,
        max_history_chars: int = 1400,
        max_summary_chars: int = 600,
    ) -> None:
        self.esc = escrow_service
        self.mod = moderation_service
        self.proxy_pool = proxy_pool
        self.bot_username = str(bot_username or "NexaPilotAppBot").lstrip("@")
        self.bot_user_id = int(bot_user_id) if bot_user_id is not None else None
        self.admin_fetcher = admin_fetcher
        self.member_resolver = member_resolver
        self.notifier = notifier
        self.user_cooldown_sec = float(user_cooldown_sec)
        self.group_max_per_minute = max(1, int(group_max_per_minute))
        self.cache_ttl_sec = float(cache_ttl_sec)
        self.admin_sync_ttl_sec = float(admin_sync_ttl_sec)
        self.max_prompt_chars = max(1200, int(max_prompt_chars))
        self.max_history_messages = max(2, int(max_history_messages))
        self.max_history_chars = max(300, int(max_history_chars))
        self.max_summary_chars = max(200, int(max_summary_chars))

        # Strictly group-scoped in-memory rate limits, active follow-up windows, sync timestamps, memory & FAQ cache
        self._user_last_ts: dict[tuple[int, int], float] = {}
        self._group_window: dict[int, deque[float]] = {}
        self._active_convo: dict[tuple[int, int], float] = {}
        self._faq_cache: dict[tuple[int, int, str], tuple[float, str]] = {}
        self._admin_sync_ts: dict[int, float] = {}
        self._group_memory_summary: dict[int, list[str]] = {}
        self._recent_listings: dict[int, list[dict[str, Any]]] = {}
        self._watchlist_notified_keys: set[tuple[int, int, str]] = set()

    # ------------------------------------------------------------------
    # Profile & Automatic Telegram Admin Sync
    # ------------------------------------------------------------------

    async def get_or_init_profile(
        self, group_chat_id: int, *, group_title: str = "", group_username: str | None = None
    ) -> dict[str, Any]:
        """Load THIS group's isolated agent profile (strictly keyed by group_chat_id)."""
        gid = int(group_chat_id)
        prof = await self.esc.store.get_group_agent_profile(gid)
        if prof is not None:
            if group_title and (not prof.get("group_title") or str(prof.get("group_title")).startswith("Group ")):
                prof["group_title"] = group_title
            if group_username and not prof.get("group_username"):
                prof["group_username"] = group_username
            return prof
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
                "watchlists": [],
            },
            "knowledge_faq": [],
            "rules_version": 1,
            "updated_by": None,
            "telegram_owner_id": None,
            "telegram_admins": [],
            "bot_permissions": {},
            "admins_synced_at": None,
        }

    async def sync_group_admins(
        self,
        group_chat_id: int,
        *,
        force: bool = False,
        group_title: str = "",
        group_username: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """
        Automatically sync Telegram group creator (owner/master), administrators, and bot permissions
        via Bot API `admin_fetcher`, caching per group with `admin_sync_ttl_sec`.
        """
        gid = int(group_chat_id)
        ts = now_ts if now_ts is not None else time.monotonic()
        profile = await self.get_or_init_profile(gid, group_title=group_title, group_username=group_username)

        if self.admin_fetcher is None:
            return profile

        last_sync = self._admin_sync_ts.get(gid)
        if not force and last_sync is not None and (ts - last_sync) < self.admin_sync_ttl_sec:
            return profile

        try:
            raw_admins = await self.admin_fetcher(gid)
        except Exception as exc:
            logger.warning("[GROUP_AGENT] Admin sync failed for group=%s: %s", gid, exc)
            return profile

        owner_id: int | None = None
        tg_admins: list[dict[str, Any]] = []
        bot_perms: dict[str, Any] = {
            "is_admin": False,
            "can_restrict_members": False,
            "can_delete_messages": False,
            "can_promote_members": False,
            "can_pin_messages": False,
        }

        for item in (raw_admins or []):
            uid = item.get("user_id")
            if uid is None:
                continue
            uid_int = int(uid)
            status = str(item.get("status") or "administrator").lower()
            is_owner = status in ("creator", "owner") or bool(item.get("is_owner"))
            uname = str(item.get("username") or "").strip().lstrip("@") or None
            is_bot = bool(item.get("is_bot"))
            is_self = bool(
                item.get("is_self")
                or (self.bot_user_id is not None and uid_int == self.bot_user_id)
                or (uname and self.bot_username and uname.lower() == self.bot_username.lower())
            )
            if is_self:
                bot_perms = {
                    "is_admin": True,
                    "can_restrict_members": bool(item.get("can_restrict_members", False)),
                    "can_delete_messages": bool(item.get("can_delete_messages", False)),
                    "can_promote_members": bool(item.get("can_promote_members", False)),
                    "can_pin_messages": bool(item.get("can_pin_messages", False)),
                }
                continue

            if is_owner:
                owner_id = uid_int

            if not is_bot:
                tg_admins.append(
                    {
                        "user_id": uid_int,
                        "username": uname,
                        "display_name": str(item.get("display_name") or "").strip() or None,
                        "custom_title": str(item.get("custom_title") or "").strip() or None,
                        "status": "owner" if is_owner else "administrator",
                        "is_owner": is_owner,
                        "is_anonymous": bool(item.get("is_anonymous", False)),
                        "can_restrict_members": bool(item.get("can_restrict_members", is_owner)),
                        "can_delete_messages": bool(item.get("can_delete_messages", is_owner)),
                        "can_promote_members": bool(item.get("can_promote_members", is_owner)),
                    }
                )

        synced_iso = datetime.now(timezone.utc).isoformat()
        updated = await self.esc.store.upsert_group_agent_profile(
            gid,
            {
                "group_title": group_title or profile.get("group_title") or f"Group {gid}",
                "group_username": group_username or profile.get("group_username"),
                "telegram_owner_id": owner_id,
                "telegram_admins": tg_admins,
                "bot_permissions": bot_perms,
                "admins_synced_at": synced_iso,
            },
        )
        self._admin_sync_ts[gid] = ts
        self._invalidate_group_cache(gid)
        return updated

    def _is_group_owner_master(self, user_id: int | None, profile: dict[str, Any]) -> bool:
        """The Telegram group creator/owner (or global bot owner) is Master for this group."""
        if user_id is None:
            return False
        uid = int(user_id)
        if self.esc.is_owner(uid):
            return True
        tg_owner = profile.get("telegram_owner_id")
        if tg_owner is not None and int(tg_owner) == uid:
            return True
        for a in (profile.get("telegram_admins") or []):
            if a.get("is_owner") and int(a.get("user_id") or 0) == uid:
                return True
        return False

    def _is_synced_telegram_admin(self, user_id: int | None, profile: dict[str, Any]) -> bool:
        if user_id is None:
            return False
        uid = int(user_id)
        if self._is_group_owner_master(uid, profile):
            return True
        for a in (profile.get("telegram_admins") or []):
            if int(a.get("user_id") or 0) == uid:
                return True
        return False

    def _get_group_owner_entry(self, profile: dict[str, Any]) -> dict[str, Any] | None:
        tg_owner = profile.get("telegram_owner_id")
        for a in (profile.get("telegram_admins") or []):
            if a.get("is_owner") or (tg_owner is not None and int(a.get("user_id") or 0) == int(tg_owner)):
                return a
        return None

    def _get_group_admin_ids_and_usernames(self, profile: dict[str, Any]) -> tuple[list[int], dict[int, str]]:
        ids: list[int] = []
        unames: dict[int, str] = {}
        if profile.get("telegram_owner_id"):
            ids.append(int(profile["telegram_owner_id"]))
        for a in (profile.get("telegram_admins") or []):
            uid = a.get("user_id")
            if uid is not None:
                uid_i = int(uid)
                if uid_i not in ids:
                    ids.append(uid_i)
                if a.get("username"):
                    unames[uid_i] = str(a["username"]).lstrip("@")
        return ids, unames

    async def _is_verified_group_manager(self, msg: GroupAgentMessage, profile: dict[str, Any] | None = None) -> tuple[bool, str]:
        """Verify non-anonymous Group Owner (Master), Escrow Admin, or Telegram Group Admin."""
        if msg.sender_id is None:
            return False, "anonymous"
        uid = int(msg.sender_id)
        if profile is not None and self._is_group_owner_master(uid, profile):
            return True, "owner"
        if self.esc.is_owner(uid):
            return True, "owner"
        if profile is not None and self._is_synced_telegram_admin(uid, profile):
            return True, "group_admin"
        if await self.mod.is_admin_or_owner(uid):
            return True, "admin"
        if msg.is_telegram_group_admin:
            return True, "group_admin"
        return False, "member"

    # ------------------------------------------------------------------
    # Trigger & Rate Limiting
    # ------------------------------------------------------------------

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

        # Natural admin management / moderation / watchlist / availability / owner queries even without "Nexa"
        if (
            _ADMIN_ROLE_QUERY_RE.search(raw)
            or _IDENTITY_ASK_RE.search(raw)
            or _ADMIN_ADD_RE.search(raw)
            or _ADMIN_REMOVE_RE.search(raw)
            or _WATCHLIST_VIEW_RE.search(raw)
            or _WATCHLIST_CANCEL_RE.search(raw)
            or _WATCHLIST_CREATE_RE.search(raw)
            or _AVAILABILITY_ASK_RE.search(raw)
        ):
            return AgentTrigger(True, True, False, "clear_group_agent_intent")

        # Natural moderation when replying to a message or mentioning a target
        if (msg.reply_to_user_id or _MENTION_RE.search(raw)) and (
            _MOD_BAN_RE.search(raw)
            or _MOD_KICK_RE.search(raw)
            or _MOD_MUTE_RE.search(raw)
            or _MOD_WARN_RE.search(raw)
            or _MOD_UNMUTE_RE.search(raw)
            or _MOD_UNBAN_RE.search(raw)
            or _MOD_DELETE_RE.search(raw)
        ):
            return AgentTrigger(True, True, False, "natural_moderation_intent")

        # Sale post -> check for watchlist matches (quietly if no matches!)
        if _SALE_LISTING_RE.search(raw):
            return AgentTrigger(True, False, True, "sale_listing_watch_check")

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

    def _invalidate_group_cache(self, group_chat_id: int) -> None:
        gid = int(group_chat_id)
        for k in [key for key in self._faq_cache if key[0] == gid]:
            self._faq_cache.pop(k, None)

    def _append_group_memory(self, group_chat_id: int, fact: str) -> None:
        """Incrementally record compact long-term memory facts for THIS group only (no secrets/wallets)."""
        gid = int(group_chat_id)
        clean = sanitize_user_reply(fact)[:180]
        if not clean:
            return
        mem = self._group_memory_summary.setdefault(gid, [])
        if clean not in mem:
            mem.append(clean)
        if len(mem) > 15:
            del mem[:-15]

    # ------------------------------------------------------------------
    # Target Resolution Helper (Reply -> @mention -> synced admins -> resolver)
    # ------------------------------------------------------------------

    async def _resolve_target_user(
        self, msg: GroupAgentMessage, profile: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Resolve a target user from reply_to, @mention (excluding bot), synced admins, or member_resolver."""
        if msg.reply_to_user_id is not None and not msg.reply_to_is_bot:
            return {
                "user_id": int(msg.reply_to_user_id),
                "username": str(msg.reply_to_username or "").lstrip("@") or None,
                "display_name": str(msg.reply_to_display_name or "").strip() or None,
                "source": "reply",
            }

        mentions = [
            m.lower()
            for m in _MENTION_RE.findall(msg.text or "")
            if m.lower() != self.bot_username.lower() and m.lower() not in ("admin", "admins")
        ]
        if mentions:
            target_uname = mentions[0]
            # 1. Check synced Telegram admins
            for a in (profile.get("telegram_admins") or []):
                if str(a.get("username") or "").lstrip("@").lower() == target_uname:
                    return {
                        "user_id": int(a["user_id"]),
                        "username": a.get("username"),
                        "display_name": a.get("display_name"),
                        "source": "synced_admin",
                    }
            # 2. Check registered escrow admins
            for a in await self.esc.store.list_escrow_admins(only_active=False):
                if str(a.get("username") or "").lstrip("@").lower() == target_uname:
                    return {
                        "user_id": int(a["telegram_user_id"]),
                        "username": a.get("username"),
                        "display_name": a.get("display_name"),
                        "source": "escrow_admin",
                    }
            # 3. Check member_resolver
            if self.member_resolver is not None:
                try:
                    mem = await self.member_resolver(int(msg.group_chat_id), target_uname)
                    if mem is not None:
                        uid = getattr(mem, "user_id", None) if not isinstance(mem, dict) else mem.get("user_id")
                        uname = getattr(mem, "username", target_uname) if not isinstance(mem, dict) else mem.get("username", target_uname)
                        dname = getattr(mem, "display_name", None) if not isinstance(mem, dict) else mem.get("display_name")
                        if uid is not None:
                            return {
                                "user_id": int(uid),
                                "username": str(uname or target_uname).lstrip("@"),
                                "display_name": dname,
                                "source": "member_resolver",
                            }
                except Exception as exc:
                    logger.debug("member_resolver lookup error: %s", exc)
            # 4. Check recent messages in this group
            for rm in reversed(msg.recent_messages or []):
                if str(rm.get("username") or "").lstrip("@").lower() == target_uname and rm.get("user_id"):
                    return {
                        "user_id": int(rm["user_id"]),
                        "username": str(rm["username"]).lstrip("@"),
                        "display_name": rm.get("display_name"),
                        "source": "recent_chat",
                    }
            return {"user_id": None, "username": target_uname, "display_name": None, "source": "unresolved_mention"}

        return None

    # ------------------------------------------------------------------
    # 1. Admin & Owner Discovery Queries
    # ------------------------------------------------------------------

    async def _handle_admin_role_query(
        self, *, msg: GroupAgentMessage, profile: dict[str, Any], cleaned_q: str, lang: str
    ) -> dict[str, Any]:
        gid = int(msg.group_chat_id)
        # Always refresh Telegram admins when someone asks who owner/admins are!
        profile = await self.sync_group_admins(
            gid, force=True, group_title=msg.group_title, group_username=msg.group_username
        )
        gname = profile.get("group_title") or msg.group_title or "এই গ্রুপ"
        tg_admins = list(profile.get("telegram_admins") or [])
        owner_entry = self._get_group_owner_entry(profile)
        other_tg_admins = [a for a in tg_admins if not a.get("is_owner")]
        bot_perms = profile.get("bot_permissions") or {}
        escrow_admins = await self.esc.store.list_escrow_admins(only_active=True)

        low = cleaned_q.lower()

        # "tumi ki admin?" / "are you admin?"
        if re.search(r"(?:tumi\s+ki\s+admin|are\s+you\s+(?:an?\s+)?admin|তুমি\s*কি\s*(?:এডমিন|অ্যাডমিন))", low):
            is_bot_adm = bool(bot_perms.get("is_admin"))
            if is_bot_adm:
                perms_list = [
                    p
                    for flag, p in (
                        ("can_restrict_members", "Restrict Members"),
                        ("can_delete_messages", "Delete Messages"),
                        ("can_pin_messages", "Pin Messages"),
                    )
                    if bot_perms.get(flag)
                ]
                p_str = ", ".join(perms_list) if perms_list else "Basic Admin"
                reply = {
                    "bn": f"হ্যাঁ, আমি {gname} গ্রুপের একজন অ্যাডমিন (পারমিশন: {p_str})। গ্রুপের ওনার বা অ্যাডমিনদের নির্দেশে মডারেশন ও Escrow সমন্বয়ে সাহায্য করতে পারি।",
                    "banglish": f"Haa, ami {gname} group-er ekjon admin (permission: {p_str}). Group owner ba admin-der nirdeshe moderation ar Escrow manage korte pari.",
                    "en": f"Yes, I am an administrator in {gname} (permissions: {p_str}). I can help with moderation and Escrow coordination.",
                }[lang]
            else:
                reply = {
                    "bn": f"না, {gname} গ্রুপে আমাকে এখনো Telegram অ্যাডমিন করা হয়নি। মডারেশন (ব্যান/মিউট/ডিলিট) করতে চাইলে গ্রুপ ওনার আমাকে Admin করে Restrict Members ও Delete Messages পারমিশন দিতে পারেন।",
                    "banglish": f"Na, {gname} group-e amake ekhono Telegram admin kora hoyni. Moderation (ban/mute/delete) korte chaile group owner amake Admin kore Restrict Members o Delete Messages permission dite paren.",
                    "en": f"No, I am not a Telegram admin in {gname} yet. For moderation actions, the group owner can promote me with Restrict Members and Delete Messages permissions.",
                }[lang]
            return {"handled": True, "route": "bot_admin_status", "reason_code": "bot_admin_status", "lang": lang, "reply_text": reply}

        # "ami ki admin?" / "am i admin?"
        if re.search(r"(?:ami\s+ki\s+admin|am\s+i\s+(?:an?\s+)?admin|আমি\s*কি\s*(?:এডমিন|অ্যাডমিন))", low):
            is_owner = self._is_group_owner_master(msg.sender_id, profile)
            is_tg_adm = self._is_synced_telegram_admin(msg.sender_id, profile)
            is_esc_adm = any(int(a.get("telegram_user_id") or 0) == int(msg.sender_id or -1) for a in escrow_admins)
            if is_owner:
                role_txt = {
                    "bn": f"হ্যাঁ! আপনি {gname} গ্রুপের Owner (Master)। আপনি Escrow অ্যাডমিন যোগ/সরাতে, লিমিট বদলাতে, নিয়ম সেট করতে এবং যেকোনো মডারেশন করতে পারবেন।",
                    "banglish": f"Haa! Apni {gname} group-er Owner (Master). Apni Escrow admin add/remove, limit change, rules set ar jekono moderation korte parben.",
                    "en": f"Yes! You are the Owner (Master) of {gname}. You can manage Escrow admins, limits, rules, and all moderation.",
                }[lang]
            elif is_tg_adm or is_esc_adm:
                extra = " + রেজিস্টার্ড Escrow অ্যাডমিন" if is_esc_adm else ""
                role_txt = {
                    "bn": f"হ্যাঁ, আপনি {gname} গ্রুপের Telegram অ্যাডমিন{extra}।",
                    "banglish": f"Haa, apni {gname} group-er Telegram admin{extra}.",
                    "en": f"Yes, you are a Telegram admin in {gname}{' (and registered Escrow admin)' if is_esc_adm else ''}.",
                }[lang]
            else:
                role_txt = {
                    "bn": f"না, আপনি বর্তমানে {gname} গ্রুপের সাধারণ সদস্য।",
                    "banglish": f"Na, apni bortomane {gname} group-er shadharon member.",
                    "en": f"No, you are currently a regular member of {gname}.",
                }[lang]
            return {"handled": True, "route": "sender_admin_status", "reason_code": "sender_admin_status", "lang": lang, "reply_text": role_txt}

        # "group er owner ke?", "মালিক কে", "admin kara?", "admin list bolo"
        owner_label = _format_admin_label(owner_entry) if owner_entry else None
        admin_labels = [_format_admin_label(a) for a in other_tg_admins]

        if lang == "bn":
            lines = [f"👑 {gname} গ্রুপের ওনার ও অ্যাডমিন তালিকা:"]
            lines.append(f"• গ্রুপ ওনার (Master): {owner_label or 'টেলিগ্রাম থেকে এখনো সিঙ্ক হয়নি'}")
            if admin_labels:
                lines.append("• Telegram অ্যাডমিন (" + str(len(admin_labels)) + " জন): " + ", ".join(admin_labels))
            elif owner_label:
                lines.append("• Telegram অ্যাডমিন: ওনার ছাড়া অন্য কোনো অ্যাডমিন নেই।")
            if escrow_admins:
                e_list = ", ".join(
                    format_user_mention(int(a["telegram_user_id"]), a.get("username"), a.get("display_name"))
                    for a in escrow_admins
                )
                lines.append(f"• রেজিস্টার্ড Escrow অ্যাডমিন ({len(escrow_admins)} জন): {e_list}")
            else:
                lines.append(
                    "• রেজিস্টার্ড Escrow অ্যাডমিন: এখনো কেউ রেজিস্টার করা হয়নি। "
                    "গ্রুপ ওনার চাইলে স্বাভাবিক ভাষায় বলতে পারেন — যেমন: 'Nexa, @username কে escrow admin হিসেবে add করো'।"
                )
            reply = "\n".join(lines)
        elif lang == "banglish":
            lines = [f"👑 {gname} group-er Owner o Admin list:"]
            lines.append(f"• Group Owner (Master): {owner_label or 'Telegram theke ekhono sync hoyni'}")
            if admin_labels:
                lines.append(f"• Telegram Admins ({len(admin_labels)} jon): " + ", ".join(admin_labels))
            elif owner_label:
                lines.append("• Telegram Admins: Owner chara onno kono admin nei.")
            if escrow_admins:
                e_list = ", ".join(
                    format_user_mention(int(a["telegram_user_id"]), a.get("username"), a.get("display_name"))
                    for a in escrow_admins
                )
                lines.append(f"• Registered Escrow Admins ({len(escrow_admins)} jon): {e_list}")
            else:
                lines.append(
                    "• Registered Escrow Admins: Ekhono keu register kora hoyni. "
                    "Group Owner chaile bolte paren: 'Nexa, @username ke escrow admin hisebe add koro'."
                )
            reply = "\n".join(lines)
        else:
            lines = [f"👑 {gname} Owner & Admin List:"]
            lines.append(f"• Group Owner (Master): {owner_label or 'Not synced from Telegram yet'}")
            if admin_labels:
                lines.append(f"• Telegram Admins ({len(admin_labels)}): " + ", ".join(admin_labels))
            elif owner_label:
                lines.append("• Telegram Admins: No additional Telegram admins besides the owner.")
            if escrow_admins:
                e_list = ", ".join(
                    format_user_mention(int(a["telegram_user_id"]), a.get("username"), a.get("display_name"))
                    for a in escrow_admins
                )
                lines.append(f"• Registered Escrow Admins ({len(escrow_admins)}): {e_list}")
            else:
                lines.append(
                    "• Registered Escrow Admins: None registered yet. "
                    "The group owner can register one naturally, e.g. 'Nexa, add @username as escrow admin'."
                )
            reply = "\n".join(lines)

        return {
            "handled": True,
            "route": "admin_role_list",
            "reason_code": "admin_role_list",
            "lang": lang,
            "telegram_owner_id": profile.get("telegram_owner_id"),
            "telegram_admins_count": len(tg_admins),
            "escrow_admins_count": len(escrow_admins),
            "reply_text": sanitize_user_reply(reply),
        }

    # ------------------------------------------------------------------
    # 2. Owner-Master Natural-Language Admin Management
    # ------------------------------------------------------------------

    async def _handle_owner_admin_management(
        self, *, msg: GroupAgentMessage, profile: dict[str, Any], cleaned_q: str, lang: str
    ) -> dict[str, Any]:
        gid = int(msg.group_chat_id)
        gname = profile.get("group_title") or msg.group_title or f"Group {gid}"

        # Refresh Telegram admins before any admin-management decision
        profile = await self.sync_group_admins(
            gid, force=True, group_title=msg.group_title, group_username=msg.group_username
        )

        # 1. Anonymous admin strictly blocked!
        if is_anonymous_admin_actor(
            user_id=msg.sender_id,
            sender_chat_id=msg.sender_chat_id,
            chat_id=gid,
            username=msg.sender_username,
        ):
            await self._audit(0, "anonymous_admin", "anonymous_admin_mgmt_blocked", gid, {"reason_code": "anonymous_admin_blocked"})
            return {
                "handled": True,
                "route": "admin_mgmt_blocked_anonymous",
                "reason_code": "anonymous_admin_blocked",
                "anonymous_blocked": True,
                "lang": "bn",
                "reply_text": (
                    "⚠️ Anonymous Admin হিসেবে অ্যাডমিন যোগ, পরিবর্তন বা অপসারণ করা যাবে না।\n"
                    "গ্রুপ Admin সেটিংস থেকে 'Remain Anonymous' বন্ধ করে নিজের অ্যাকাউন্ট থেকে বলুন।"
                ),
            }

        target = await self._resolve_target_user(msg, profile)
        owner_entry = self._get_group_owner_entry(profile)
        owner_label = _format_admin_label(owner_entry) if owner_entry else "গ্রুপ ওনার"
        actor_tag = format_user_mention(msg.sender_id, msg.sender_username, msg.sender_display_name)
        is_owner_master = self._is_group_owner_master(msg.sender_id, profile)

        # 2. Non-owner attempting admin management -> polite refusal naming real owner + DM escalate to owner!
        if not is_owner_master:
            target_label = (
                format_user_mention(target.get("user_id"), target.get("username"), target.get("display_name"))
                if target
                else "নির্দিষ্ট ব্যবহারকারী"
            )
            dm_notice = ""
            if self.notifier is not None and profile.get("telegram_owner_id"):
                owner_uid = int(profile["telegram_owner_id"])
                _, unames = self._get_group_admin_ids_and_usernames(profile)
                dm_res = await self.notifier.notify_admins(
                    group_chat_id=gid,
                    group_title=gname,
                    event_type="admin_request_escalation",
                    target_admin_ids=[owner_uid],
                    admin_usernames=unames,
                    lang=lang,
                    message_text=AdminNotificationService.format_admin_change_dm(
                        group_title=gname,
                        actor_tag=actor_tag,
                        action_summary=f"{actor_tag} অনুরোধ করেছেন ({target_label}): \"{cleaned_q[:160]}\" — শুধু ওনার হিসেবে আপনি অনুমোদন করতে পারবেন।",
                    ),
                )
                dm_notice = dm_res.get("start_bot_notice") or ""

            await self._audit(
                int(msg.sender_id or 0),
                "non_owner",
                "admin_mgmt_refused_non_owner",
                gid,
                {"target": target_label, "reason_code": "owner_master_only"},
            )
            reply = {
                "bn": (
                    f"🚫 শুধুমাত্র এই গ্রুপের Owner (Master) {owner_label} অ্যাডমিন যোগ/পরিবর্তন করতে পারবেন।\n"
                    f"• Telegram অ্যাডমিন বানাতে হলে ওনার গ্রুপ সেটিংস থেকে Promote করবেন।\n"
                    f"• NexaPilot Escrow অ্যাডমিন রেজিস্টার করতে হলে ওনার আমাকে গ্রুপে বলবেন।\n"
                    f"আমি {target_label}-এর অনুরোধটি ওনারকে প্রাইভেট DM-এ জানিয়ে দিয়েছি।"
                ),
                "banglish": (
                    f"🚫 Shudhu ei group-er Owner (Master) {owner_label} admin add/change korte parben.\n"
                    f"• Telegram admin banate hole owner Group Settings theke promote korben.\n"
                    f"• NexaPilot Escrow admin register korte hole owner amake group-e bolben.\n"
                    f"Ami {target_label}-er request-ta owner-ke private DM-e janiye diyechi."
                ),
                "en": (
                    f"🚫 Only this group's Owner (Master), {owner_label}, can add or manage admins.\n"
                    f"• Telegram admin promotion is done by the owner in Telegram Group Settings.\n"
                    f"• NexaPilot Escrow admin registration is managed by the owner here.\n"
                    f"I have forwarded this request for {target_label} to the owner via private DM."
                ),
            }[lang]
            if dm_notice:
                reply = f"{reply}\n{dm_notice}"
            return {
                "handled": True,
                "route": "admin_mgmt_refused_non_owner",
                "reason_code": "owner_master_only",
                "permission_denied": True,
                "escalated_to_owner": bool(profile.get("telegram_owner_id")),
                "lang": lang,
                "reply_text": sanitize_user_reply(reply),
            }

        # 3. Owner/Master IS asking, but target is missing/ambiguous -> ask ONE clear clarifying question (NEVER silence!)
        if target is None or target.get("user_id") is None:
            reply = {
                "bn": (
                    "👑 আপনি কাকে Escrow অ্যাডমিন হিসেবে যোগ বা পরিবর্তন করতে চান তা পরিষ্কার বোঝা যায়নি।\n"
                    "অনুগ্রহ করে তার মেসেজে Reply দিন অথবা @username মেনশন করে বলুন (যেমন: 'Nexa, @username কে escrow admin হিসেবে add করো')।\n"
                    "(নোট: Telegram-এর সাধারণ অ্যাডমিন প্রমোশন গ্রুপ সেটিংস থেকে করতে হয়, আর Escrow অ্যাডমিন আমি এখান থেকেই রেজিস্টার করে দেব।)"
                ),
                "banglish": (
                    "👑 Apni kake Escrow admin hisebe add ba change korte chan ta clear bojha jayni.\n"
                    "Please tar message-e Reply din ba @username mention kore bolun (jemon: 'Nexa, @username ke escrow admin hisebe add koro').\n"
                    "(Note: Telegram group admin promotion Group Settings theke korte hoy, ar Escrow admin ami ekhan thekei register kore dibo.)"
                ),
                "en": (
                    "👑 Please clarify which user you want to add or update as an Escrow admin — reply to their message or mention their @username.\n"
                    "(Note: Telegram admin promotion is done in Group Settings; NexaPilot Escrow admin registration is handled right here.)"
                ),
            }[lang]
            return {
                "handled": True,
                "route": "admin_mgmt_clarify_target",
                "reason_code": "missing_target",
                "lang": lang,
                "reply_text": sanitize_user_reply(reply),
            }

        target_uid = int(target["user_id"])
        target_uname = target.get("username")
        target_dname = target.get("display_name")
        target_tag = format_user_mention(target_uid, target_uname, target_dname)
        admin_ids, admin_unames = self._get_group_admin_ids_and_usernames(profile)
        notify_ids = list({int(msg.sender_id), target_uid})

        # A. Remove Escrow Admin
        if _ADMIN_REMOVE_RE.search(cleaned_q):
            existing = await self.esc.store.get_escrow_admin(target_uid)
            if existing is None:
                reply = {
                    "bn": f"ℹ️ {target_tag} বর্তমানে Escrow অ্যাডমিন তালিকায় নেই।",
                    "banglish": f"ℹ️ {target_tag} bortomane Escrow admin list-e nei.",
                    "en": f"ℹ️ {target_tag} is not currently registered as an Escrow admin.",
                }[lang]
                return {"handled": True, "route": "admin_remove_not_found", "reason_code": "not_found", "lang": lang, "reply_text": reply}

            await self.esc.store.upsert_escrow_admin(
                {**existing, "telegram_user_id": target_uid, "is_active": False, "status": "offline"}
            )
            await self._audit(int(msg.sender_id), "owner", "owner_remove_escrow_admin", gid, {"target_user_id": target_uid})
            self._append_group_memory(gid, f"Owner removed {target_tag} from Escrow admins.")
            dm_notice = ""
            if self.notifier is not None:
                dm_res = await self.notifier.notify_admins(
                    group_chat_id=gid,
                    group_title=gname,
                    event_type="admin_removed",
                    target_admin_ids=notify_ids,
                    admin_usernames={**admin_unames, target_uid: target_uname or ""},
                    lang=lang,
                    message_text=AdminNotificationService.format_admin_change_dm(
                        group_title=gname,
                        actor_tag=actor_tag,
                        action_summary=f"{target_tag}-কে Escrow অ্যাডমিন তালিকা থেকে সরানো হয়েছে।",
                    ),
                )
                dm_notice = dm_res.get("start_bot_notice") or ""
            reply = {
                "bn": f"✅ {target_tag}-কে Escrow অ্যাডমিন তালিকা থেকে সরানো হয়েছে।",
                "banglish": f"✅ {target_tag}-ke Escrow admin list theke sorano hoyeche.",
                "en": f"✅ Removed {target_tag} from registered Escrow admins.",
            }[lang]
            if dm_notice:
                reply = f"{reply}\n{dm_notice}"
            return {"handled": True, "route": "admin_removed", "reason_code": "owner_remove_escrow_admin", "lang": lang, "reply_text": sanitize_user_reply(reply)}

        # B. Change Limit (only when NOT adding a new admin with an initial limit)
        if _ADMIN_LIMIT_RE.search(cleaned_q) and not _ADMIN_ADD_RE.search(cleaned_q):
            norm_q = cleaned_q.translate(_BN_DIGIT_MAP)
            m_lim = re.search(r"([0-9][0-9,]{2,8})", norm_q)
            if not m_lim:
                return {
                    "handled": True,
                    "route": "admin_limit_clarify",
                    "reason_code": "missing_limit_amount",
                    "lang": lang,
                    "reply_text": f"👑 {target_tag}-এর নতুন ডিল লিমিট কত টাকা করতে চান? (যেমন: 5000 টাকা)",
                }
            new_limit = float(m_lim.group(1).replace(",", ""))
            existing = await self.esc.store.get_escrow_admin(target_uid)
            if existing is None:
                return {
                    "handled": True,
                    "route": "admin_limit_not_found",
                    "reason_code": "not_found",
                    "lang": lang,
                    "reply_text": f"ℹ️ {target_tag} এখনো Escrow অ্যাডমিন হিসেবে রেজিস্টার করা নেই। আগে তাকে Escrow অ্যাডমিন হিসেবে অ্যাড করুন।",
                }
            await self.esc.store.upsert_escrow_admin(
                {**existing, "telegram_user_id": target_uid, "max_deal_amount": new_limit}
            )
            lim_s = _format_money(new_limit)
            await self._audit(int(msg.sender_id), "owner", "owner_update_admin_limit", gid, {"target_user_id": target_uid, "max_deal_amount": new_limit})
            self._append_group_memory(gid, f"Owner set {target_tag} deal limit to {lim_s} BDT.")
            dm_notice = ""
            if self.notifier is not None:
                dm_res = await self.notifier.notify_admins(
                    group_chat_id=gid,
                    group_title=gname,
                    event_type="admin_limit_updated",
                    target_admin_ids=notify_ids,
                    admin_usernames={**admin_unames, target_uid: target_uname or ""},
                    lang=lang,
                    message_text=AdminNotificationService.format_admin_change_dm(
                        group_title=gname,
                        actor_tag=actor_tag,
                        action_summary=f"{target_tag}-এর ডিল লিমিট {lim_s} টাকা করা হয়েছে।",
                    ),
                )
                dm_notice = dm_res.get("start_bot_notice") or ""
            reply = {
                "bn": f"✅ {target_tag}-এর সর্বোচ্চ ডিল লিমিট {lim_s} টাকা সেট করা হয়েছে।",
                "banglish": f"✅ {target_tag}-er max deal limit {lim_s} taka set kora hoyeche.",
                "en": f"✅ Updated {target_tag}'s max deal limit to {lim_s} BDT.",
            }[lang]
            if dm_notice:
                reply = f"{reply}\n{dm_notice}"
            return {"handled": True, "route": "admin_limit_updated", "reason_code": "owner_update_admin_limit", "new_limit": new_limit, "lang": lang, "reply_text": sanitize_user_reply(reply)}

        # C. Set Active / Inactive
        if _ADMIN_STATUS_RE.search(cleaned_q):
            low_q = cleaned_q.lower()
            set_inactive = any(k in low_q for k in ("inactive", "offline", "deactivate", "ইনঅ্যাক্টিভ", "অফলাইন"))
            existing = await self.esc.store.get_escrow_admin(target_uid)
            if existing is None:
                return {
                    "handled": True,
                    "route": "admin_status_not_found",
                    "reason_code": "not_found",
                    "lang": lang,
                    "reply_text": f"ℹ️ {target_tag} এখনো Escrow অ্যাডমিন হিসেবে রেজিস্টার করা নেই।",
                }
            new_status = "offline" if set_inactive else "online"
            await self.esc.store.upsert_escrow_admin(
                {**existing, "telegram_user_id": target_uid, "status": new_status, "is_active": not set_inactive}
            )
            await self._audit(int(msg.sender_id), "owner", "owner_update_admin_status", gid, {"target_user_id": target_uid, "status": new_status, "is_active": not set_inactive})
            dm_notice = ""
            if self.notifier is not None:
                dm_res = await self.notifier.notify_admins(
                    group_chat_id=gid,
                    group_title=gname,
                    event_type="admin_status_updated",
                    target_admin_ids=notify_ids,
                    admin_usernames={**admin_unames, target_uid: target_uname or ""},
                    lang=lang,
                    message_text=AdminNotificationService.format_admin_change_dm(
                        group_title=gname,
                        actor_tag=actor_tag,
                        action_summary=f"{target_tag}-এর Escrow অ্যাডমিন স্ট্যাটাস {'Inactive/Offline' if set_inactive else 'Active/Online'} করা হয়েছে।",
                    ),
                )
                dm_notice = dm_res.get("start_bot_notice") or ""
            st_label = "Inactive" if set_inactive else "Active"
            reply = {
                "bn": f"✅ {target_tag}-কে এখন {st_label} রাখা হয়েছে।",
                "banglish": f"✅ {target_tag}-ke ekhon {st_label} rakha hoyeche.",
                "en": f"✅ {target_tag} is now marked as {st_label}.",
            }[lang]
            if dm_notice:
                reply = f"{reply}\n{dm_notice}"
            return {"handled": True, "route": "admin_status_updated", "reason_code": "owner_update_admin_status", "is_active": not set_inactive, "lang": lang, "reply_text": sanitize_user_reply(reply)}

        # D. Add / Register Escrow Admin (with masked wallet safety + non-Telegram-admin check)
        is_target_tg_admin = self._is_synced_telegram_admin(target_uid, profile)
        has_explicit_non_admin_confirm = any(k in cleaned_q.lower() for k in ("confirm", "haan", "হ্যাঁ", "non-admin"))
        if profile.get("telegram_admins") and not is_target_tg_admin and not has_explicit_non_admin_confirm:
            reply = {
                "bn": (
                    f"⚠️ {target_tag} বর্তমানে এই গ্রুপের Telegram অ্যাডমিন নন।\n"
                    f"আপনি কি নিশ্চিতভাবে তাকে শুধু Escrow অ্যাডমিন হিসেবে যোগ করতে চান? "
                    f"নিশ্চিত হলে লিখুন: 'Nexa, {target_tag} কে escrow admin হিসেবে confirm add করো'।"
                ),
                "banglish": (
                    f"⚠️ {target_tag} bortomane ei group-er Telegram admin non.\n"
                    f"Apni ki nishchitbhabe take shudhu Escrow admin hisebe add korte chan? "
                    f"Confirm hole likhun: 'Nexa, {target_tag} ke escrow admin hisebe confirm add koro'."
                ),
                "en": (
                    f"⚠️ {target_tag} is not currently a Telegram admin in this group.\n"
                    f"Are you sure you want to register them as an Escrow admin? Reply with 'confirm' to proceed."
                ),
            }[lang]
            return {"handled": True, "route": "admin_add_confirm_non_tg", "reason_code": "non_telegram_admin_confirm_needed", "lang": lang, "reply_text": sanitize_user_reply(reply)}

        # Extract optional wallet & limit safely (NEVER PIN/OTP!)
        m_wallet = _BD_WALLET_EXTRACT_RE.search(cleaned_q)
        raw_wallet = normalize_bd_wallet(m_wallet.group(1)) if m_wallet else None
        masked_wallet = mask_bd_wallet(raw_wallet) if raw_wallet else None
        norm_q = cleaned_q.translate(_BN_DIGIT_MAP)
        m_lim = re.search(r"limit\s*([0-9][0-9,]{2,8})|([0-9][0-9,]{2,8})\s*(?:taka|tk|bdt|টাকা)", norm_q, re.IGNORECASE)
        limit_val = 5000.0
        if m_lim:
            raw_num = (m_lim.group(1) or m_lim.group(2) or "").replace(",", "")
            if raw_num and raw_num != (raw_wallet or ""):
                try:
                    limit_val = max(500.0, float(raw_num))
                except ValueError:
                    pass

        is_nagad = "nagad" in cleaned_q.lower() or "নগদ" in cleaned_q
        await self.esc.store.upsert_escrow_admin(
            {
                "telegram_user_id": target_uid,
                "username": target_uname,
                "display_name": target_dname,
                "bkash_number": raw_wallet if (raw_wallet and not is_nagad) else None,
                "nagad_number": raw_wallet if (raw_wallet and is_nagad) else None,
                "status": "online",
                "max_active_deals": 5,
                "max_deal_amount": limit_val,
                "fee_share_percent": 50.0,
                "is_active": True,
            }
        )
        lim_s = _format_money(limit_val)
        wallet_note_bn = f"ওয়ালেট: {masked_wallet}" if masked_wallet else f"ওয়ালেট এখনো সেট করা হয়নি — @{self.bot_username} DM বা Mini App থেকে নিরাপদে bKash/Nagad নাম্বার সেট করুন (কখনো PIN/OTP দেবেন না)"
        wallet_note_bl = f"Wallet: {masked_wallet}" if masked_wallet else f"Wallet ekhono set hoyni — @{self.bot_username} DM ba Mini App theke safely bKash/Nagad number set korun (kokhono PIN/OTP diben na)"
        wallet_note_en = f"Wallet: {masked_wallet}" if masked_wallet else f"Wallet not set yet — set bKash/Nagad safely via @{self.bot_username} DM or Mini App (never share PIN/OTP)"

        await self._audit(
            int(msg.sender_id),
            "owner",
            "owner_add_escrow_admin",
            gid,
            {"target_user_id": target_uid, "masked_wallet": masked_wallet, "max_deal_amount": limit_val},
        )
        self._append_group_memory(gid, f"Owner registered {target_tag} as Escrow admin (limit {lim_s} BDT).")

        dm_notice = ""
        if self.notifier is not None:
            dm_res = await self.notifier.notify_admins(
                group_chat_id=gid,
                group_title=gname,
                event_type="admin_added",
                target_admin_ids=notify_ids,
                admin_usernames={**admin_unames, target_uid: target_uname or ""},
                lang=lang,
                message_text=AdminNotificationService.format_admin_change_dm(
                    group_title=gname,
                    actor_tag=actor_tag,
                    action_summary=f"{target_tag}-কে Escrow অ্যাডমিন হিসেবে যোগ করা হয়েছে। লিমিট: {lim_s} টাকা। {wallet_note_bn}।",
                ),
            )
            dm_notice = dm_res.get("start_bot_notice") or ""

        reply = {
            "bn": f"✅ {target_tag}-কে এই গ্রুপের Escrow অ্যাডমিন হিসেবে যোগ করা হয়েছে।\n• লিমিট: {lim_s} টাকা\n• {wallet_note_bn}",
            "banglish": f"✅ {target_tag}-ke ei group-er Escrow admin hisebe add kora hoyeche.\n• Limit: {lim_s} taka\n• {wallet_note_bl}",
            "en": f"✅ Registered {target_tag} as an Escrow admin for this group.\n• Limit: {lim_s} BDT\n• {wallet_note_en}",
        }[lang]
        if dm_notice:
            reply = f"{reply}\n{dm_notice}"
        return {
            "handled": True,
            "route": "admin_added",
            "reason_code": "owner_add_escrow_admin",
            "target_user_id": target_uid,
            "masked_wallet": masked_wallet,
            "lang": lang,
            "reply_text": sanitize_user_reply(reply),
        }

    # ------------------------------------------------------------------
    # 3. Natural-Language Moderation (Bangla / Banglish / English)
    # ------------------------------------------------------------------

    def _detect_moderation_action(self, cleaned_q: str) -> str | None:
        if _MOD_UNBAN_RE.search(cleaned_q):
            return "unban"
        if _MOD_UNMUTE_RE.search(cleaned_q):
            return "unmute"
        if _MOD_DELETE_RE.search(cleaned_q):
            return "delete"
        if _MOD_BAN_RE.search(cleaned_q):
            return "ban"
        if _MOD_KICK_RE.search(cleaned_q):
            return "kick"
        if _MOD_MUTE_RE.search(cleaned_q):
            return "mute"
        if _MOD_WARN_RE.search(cleaned_q):
            return "warn"
        return None

    async def _handle_natural_moderation(
        self, *, msg: GroupAgentMessage, profile: dict[str, Any], cleaned_q: str, action: str, lang: str
    ) -> dict[str, Any]:
        gid = int(msg.group_chat_id)
        gname = profile.get("group_title") or msg.group_title or f"Group {gid}"

        # Refresh admins & bot permissions before any moderation decision
        profile = await self.sync_group_admins(
            gid, force=True, group_title=msg.group_title, group_username=msg.group_username
        )

        # 1. Anonymous admin strictly blocked!
        if is_anonymous_admin_actor(
            user_id=msg.sender_id,
            sender_chat_id=msg.sender_chat_id,
            chat_id=gid,
            username=msg.sender_username,
        ):
            await self._audit(0, "anonymous_admin", "anonymous_mod_blocked", gid, {"action": action})
            return {
                "handled": True,
                "route": "moderation_blocked_anonymous",
                "reason_code": "anonymous_admin_blocked",
                "anonymous_blocked": True,
                "lang": "bn",
                "reply_text": (
                    "⚠️ Anonymous Admin হিসেবে ব্যান, মিউট, কিক বা ওয়ার্নিং দেওয়া যাবে না।\n"
                    "গ্রুপ Admin সেটিংস থেকে 'Remain Anonymous' বন্ধ করে নিজের অ্যাকাউন্ট থেকে নির্দেশ দিন।"
                ),
            }

        target = await self._resolve_target_user(msg, profile)
        target_tag = (
            format_user_mention(target.get("user_id"), target.get("username"), target.get("display_name"))
            if target
            else "অনির্দিষ্ট ব্যবহারকারী"
        )
        actor_tag = format_user_mention(msg.sender_id, msg.sender_username, msg.sender_display_name)
        allowed, actor_role = await self._is_verified_group_manager(msg, profile)

        # 2. Ordinary member cannot order moderation -> refuse + forward report to admins via private DM!
        if not allowed:
            admin_ids, admin_unames = self._get_group_admin_ids_and_usernames(profile)
            dm_notice = ""
            if self.notifier is not None and admin_ids:
                dm_res = await self.notifier.notify_admins(
                    group_chat_id=gid,
                    group_title=gname,
                    event_type="moderation_report",
                    target_admin_ids=admin_ids,
                    admin_usernames=admin_unames,
                    lang=lang,
                    message_text=AdminNotificationService.format_moderation_report_dm(
                        group_title=gname,
                        reporter_tag=actor_tag,
                        target_tag=target_tag,
                        reason=cleaned_q,
                    ),
                )
                dm_notice = dm_res.get("start_bot_notice") or ""
            await self._audit(int(msg.sender_id or 0), "member", "member_mod_report_forwarded", gid, {"action_requested": action, "target": target_tag})
            reply = {
                "bn": f"🛡️ সাধারণ সদস্য হিসেবে সরাসরি {action} করা যাবে না। তবে আপনার অভিযোগটি ({target_tag}) গ্রুপের অ্যাডমিনদের প্রাইভেট DM-এ পাঠিয়ে দেওয়া হয়েছে — তারা যাচাই করে ব্যবস্থা নেবেন।",
                "banglish": f"🛡️ Shadharon member hisebe sorasori {action} kora jabe na. Tobe apnar report-ta ({target_tag}) group admin-der private DM-e pathiye dewa hoyeche — tara check kore babostha niben.",
                "en": f"🛡️ Regular members cannot execute {action} directly. I have forwarded your report about {target_tag} to the group admins via private DM for review.",
            }[lang]
            if dm_notice:
                reply = f"{reply}\n{dm_notice}"
            return {
                "handled": True,
                "route": "moderation_report_forwarded",
                "reason_code": "member_report_forwarded",
                "permission_denied": True,
                "report_forwarded": True,
                "lang": lang,
                "reply_text": sanitize_user_reply(reply),
            }

        # 3. Delete action needs reply_to_message_id; other actions need a clear target (NEVER guess!)
        if action == "delete":
            if msg.reply_to_message_id is None:
                return {
                    "handled": True,
                    "route": "moderation_clarify_target",
                    "reason_code": "missing_reply_message",
                    "lang": lang,
                    "reply_text": {
                        "bn": "❓ কোন মেসেজটি ডিলিট করতে চান? দয়া করে সেই মেসেজে Reply দিয়ে বলুন।",
                        "banglish": "❓ Kon message-ta delete korte chan? Please sei message-e Reply diye bolun.",
                        "en": "❓ Which message should I delete? Please reply directly to that message.",
                    }[lang],
                }
        elif target is None or target.get("user_id") is None:
            return {
                "handled": True,
                "route": "moderation_clarify_target",
                "reason_code": "missing_target",
                "lang": lang,
                "reply_text": {
                    "bn": f"❓ কাকে {action} করতে চান? অনুগ্রহ করে তার মেসেজে Reply দিন অথবা @username মেনশন করুন।",
                    "banglish": f"❓ Kake {action} korte chan? Please tar message-e Reply din ba @username mention korun.",
                    "en": f"❓ Who should I {action}? Please reply to their message or mention their @username.",
                }[lang],
            }

        target_uid = int(target["user_id"]) if (target and target.get("user_id") is not None) else None

        # 4. Hierarchy Protection (protect bot, group owner, and equal admins!)
        if target_uid is not None and action in ("ban", "kick", "mute", "warn"):
            if self.bot_user_id is not None and target_uid == self.bot_user_id:
                return {
                    "handled": True,
                    "route": "moderation_hierarchy_blocked",
                    "reason_code": "cannot_moderate_bot",
                    "lang": lang,
                    "reply_text": "🛡️ আমি নিজেকে ব্যান, কিক বা মিউট করতে পারি না।",
                }
            if self._is_group_owner_master(target_uid, profile):
                return {
                    "handled": True,
                    "route": "moderation_hierarchy_blocked",
                    "reason_code": "cannot_moderate_owner",
                    "lang": lang,
                    "reply_text": {
                        "bn": "🛡️ গ্রুপ ওনার (Master)-এর বিরুদ্ধে মডারেশন অ্যাকশন নেওয়া যাবে না।",
                        "banglish": "🛡️ Group Owner (Master)-er biruddhe moderation action newa jabe na.",
                        "en": "🛡️ Cannot perform moderation actions against the Group Owner (Master).",
                    }[lang],
                }
            if self._is_synced_telegram_admin(target_uid, profile) and not self._is_group_owner_master(msg.sender_id, profile):
                return {
                    "handled": True,
                    "route": "moderation_hierarchy_blocked",
                    "reason_code": "cannot_moderate_equal_admin",
                    "lang": lang,
                    "reply_text": {
                        "bn": "🛡️ একজন অ্যাডমিন আরেকজন অ্যাডমিনকে ব্যান/মিউট/ওয়ার্নিং দিতে পারবেন না — শুধু গ্রুপ ওনার (Master) পারবেন।",
                        "banglish": "🛡️ Ekjon admin arekjon admin-ke ban/mute/warning dite parben na — shudhu Group Owner (Master) parben.",
                        "en": "🛡️ An admin cannot moderate another admin — only the Group Owner (Master) can.",
                    }[lang],
                }

        # 5. Bot Telegram Permission Check (explain exact permission needed if missing!)
        bot_perms = profile.get("bot_permissions") or {}
        if bot_perms:
            if action in ("ban", "kick", "mute", "unmute", "unban") and not bot_perms.get("can_restrict_members", False):
                return {
                    "handled": True,
                    "route": "moderation_missing_bot_perm",
                    "reason_code": "missing_can_restrict_members",
                    "missing_permission": "can_restrict_members",
                    "lang": lang,
                    "reply_text": {
                        "bn": "⚠️ এই অ্যাকশনটি করার জন্য আমার Telegram পারমিশন নেই। অনুগ্রহ করে গ্রুপ ওনার আমাকে Admin সেটিংস থেকে 'Restrict Members' পারমিশন দিন।",
                        "banglish": "⚠️ Ei action-ta korar jonno amar Telegram permission nei. Please group owner amake Admin settings theke 'Restrict Members' permission din.",
                        "en": "⚠️ I don't have the required Telegram permission for this. Please ask the group owner to grant me the 'Restrict Members' admin permission.",
                    }[lang],
                }
            if action == "delete" and not bot_perms.get("can_delete_messages", False):
                return {
                    "handled": True,
                    "route": "moderation_missing_bot_perm",
                    "reason_code": "missing_can_delete_messages",
                    "missing_permission": "can_delete_messages",
                    "lang": lang,
                    "reply_text": {
                        "bn": "⚠️ মেসেজ ডিলিট করার জন্য আমার পারমিশন নেই। অনুগ্রহ করে গ্রুপ ওনার আমাকে 'Delete Messages' পারমিশন দিন।",
                        "banglish": "⚠️ Message delete korar jonno amar permission nei. Please group owner amake 'Delete Messages' permission din.",
                        "en": "⚠️ I don't have permission to delete messages. Please ask the group owner to grant me the 'Delete Messages' admin permission.",
                    }[lang],
                }

        # 6. Parse duration & reason, execute store side-effects (for warn), audit, and DM-notify admins!
        dur_sec, dur_label = parse_moderation_duration(cleaned_q)
        if action == "mute" and dur_sec is None:
            dur_sec, dur_label = 3600, "1 hour(s)"

        # Extract concise reason (strip action verb + mention)
        reason_clean = _MENTION_RE.sub("", cleaned_q).strip(" ,.-")
        reason_clean = reason_clean[:180] or f"Admin {action}"

        warn_num: int | None = None
        if action == "warn" and target_uid is not None:
            w_res = await self.mod.issue_warning(
                group_chat_id=gid,
                target_user_id=target_uid,
                target_username=target.get("username") if target else None,
                reason=reason_clean,
                issued_by=int(msg.sender_id),
                is_system=True,
            )
            warn_num = int(w_res.get("warning_number") or 1)

        await self._audit(
            int(msg.sender_id),
            actor_role,
            f"natural_mod_{action}",
            gid,
            {
                "target_user_id": target_uid,
                "action": action,
                "duration_seconds": dur_sec,
                "reason": reason_clean,
            },
        )
        self._append_group_memory(gid, f"Moderation: {actor_tag} issued {action} on {target_tag} ({reason_clean[:80]}).")

        # Private DM notify group owner/admins + safe best-effort DM to target
        admin_ids, admin_unames = self._get_group_admin_ids_and_usernames(profile)
        dm_notice = ""
        if self.notifier is not None:
            if admin_ids:
                dur_part = f" ({dur_label})" if dur_label else ""
                dm_res = await self.notifier.notify_admins(
                    group_chat_id=gid,
                    group_title=gname,
                    event_type=f"moderation_{action}",
                    target_admin_ids=admin_ids,
                    admin_usernames=admin_unames,
                    lang=lang,
                    message_text=(
                        f"🛡️ মডারেশন লগ ({gname})\n"
                        f"• অ্যাকশন: {action.upper()}{dur_part}\n"
                        f"• টার্গেট: {target_tag}\n"
                        f"• এডমিন: {actor_tag}\n"
                        f"• কারণ: {reason_clean}"
                    ),
                )
                dm_notice = dm_res.get("start_bot_notice") or ""
            if target_uid is not None and action in ("warn", "mute", "ban", "kick"):
                await self.notifier.notify_user_dm(
                    user_id=target_uid,
                    message_text=f"ℹ️ {gname} গ্রুপে আপনার বিরুদ্ধে {action.upper()} অ্যাকশন নেওয়া হয়েছে। কারণ: {reason_clean}",
                )

        dur_str = f" ({dur_label})" if dur_label else ""
        warn_str = f" (#{warn_num})" if warn_num is not None else ""
        reply = {
            "bn": f"🛡️ সম্পন্ন: {target_tag}-এর উপর {action.upper()}{warn_str}{dur_str} প্রয়োগ করা হয়েছে।\n• কারণ: {reason_clean}",
            "banglish": f"🛡️ Done: {target_tag}-er upor {action.upper()}{warn_str}{dur_str} apply kora hoyeche.\n• Reason: {reason_clean}",
            "en": f"🛡️ Done: Applied {action.upper()}{warn_str}{dur_str} on {target_tag}.\n• Reason: {reason_clean}",
        }[lang]
        if dm_notice:
            reply = f"{reply}\n{dm_notice}"

        return {
            "handled": True,
            "route": f"moderation_{action}",
            "reason_code": f"natural_mod_{action}",
            "lang": lang,
            "telegram_moderation_action": {
                "action": action,
                "target_user_id": target_uid,
                "target_username": target.get("username") if target else None,
                "duration_seconds": dur_sec,
                "reply_to_message_id": msg.reply_to_message_id,
                "reason": reason_clean,
            },
            "reply_text": sanitize_user_reply(reply),
        }

    # ------------------------------------------------------------------
    # 4. Per-Group Buy-Request / Watchlist & Availability
    # ------------------------------------------------------------------

    async def _get_active_watchlists(self, gid: int, profile: dict[str, Any]) -> list[dict[str, Any]]:
        structured = dict(profile.get("structured_rules") or {})
        raw = list(structured.get("watchlists") or [])
        now_iso = datetime.now(timezone.utc).isoformat()
        active = [w for w in raw if not w.get("expires_at") or str(w["expires_at"]) > now_iso]
        return active

    async def _save_watchlists(self, gid: int, profile: dict[str, Any], watchlists: list[dict[str, Any]]) -> None:
        structured = dict(profile.get("structured_rules") or {})
        structured["watchlists"] = watchlists[-50:]
        await self.esc.store.upsert_group_agent_profile(
            gid,
            {
                "group_title": profile.get("group_title") or f"Group {gid}",
                "structured_rules": structured,
            },
        )

    async def _handle_watchlist_or_availability(
        self, *, msg: GroupAgentMessage, profile: dict[str, Any], cleaned_q: str, lang: str
    ) -> dict[str, Any] | None:
        gid = int(msg.group_chat_id)
        uid = int(msg.sender_id or 0)
        user_tag = format_user_mention(msg.sender_id, msg.sender_username, msg.sender_display_name)
        watchlists = await self._get_active_watchlists(gid, profile)

        # A. View My Watchlist
        if _WATCHLIST_VIEW_RE.search(cleaned_q):
            mine = [w for w in watchlists if int(w.get("user_id") or 0) == uid]
            if not mine:
                reply = {
                    "bn": "📋 এই গ্রুপে আপনার কোনো সক্রিয় ওয়াচলিস্ট নেই। কোনো আইটেম খুঁজলে বলুন — যেমন: 'Redmi মোবাইল বিক্রি হলে আমাকে মেনশন করিও'।",
                    "banglish": "📋 Ei group-e apnar kono active watchlist nei. Kono item khujle bolun — jemon: 'Redmi mobile sell hole amake mention korio'.",
                    "en": "📋 You have no active watchlists in this group. Ask me to mention you if an item is posted!",
                }[lang]
            else:
                items = [
                    f"• {', '.join(w.get('keywords') or [])}" + (f" (বাজেট ~{_format_money(w['budget'])} টাকা)" if w.get("budget") else "")
                    for w in mine
                ]
                reply = {
                    "bn": "📋 এই গ্রুপে আপনার সক্রিয় ওয়াচলিস্ট:\n" + "\n".join(items),
                    "banglish": "📋 Ei group-e apnar active watchlist:\n" + "\n".join(items),
                    "en": "📋 Your active watchlists in this group:\n" + "\n".join(items),
                }[lang]
            return {"handled": True, "route": "watchlist_view", "reason_code": "watchlist_view", "lang": lang, "reply_text": sanitize_user_reply(reply)}

        # B. Cancel Watchlist
        if _WATCHLIST_CANCEL_RE.search(cleaned_q):
            kws, _ = _extract_watch_keywords_and_budget(cleaned_q)
            removed = 0
            remaining: list[dict[str, Any]] = []
            for w in watchlists:
                if int(w.get("user_id") or 0) == uid:
                    w_kws = set(w.get("keywords") or [])
                    if not kws or w_kws.intersection(kws):
                        removed += 1
                        continue
                remaining.append(w)
            await self._save_watchlists(gid, profile, remaining)
            reply = {
                "bn": f"✅ আপনার {removed}টি ওয়াচলিস্ট বন্ধ করা হয়েছে।" if removed else "ℹ️ বন্ধ করার মতো কোনো ওয়াচলিস্ট পাওয়া যায়নি।",
                "banglish": f"✅ Apnar {removed}-ti watchlist bondho kora hoyeche." if removed else "ℹ️ Bondho korar moto kono watchlist pawa jayni.",
                "en": f"✅ Cancelled {removed} watchlist item(s)." if removed else "ℹ️ No matching watchlist item found to cancel.",
            }[lang]
            return {"handled": True, "route": "watchlist_cancelled", "reason_code": "watchlist_cancelled", "removed_count": removed, "lang": lang, "reply_text": sanitize_user_reply(reply)}

        # C. Create Watchlist (also catches inbox-request redirects like "14000 redmi ... inbox kore dio"!)
        if _WATCHLIST_CREATE_RE.search(cleaned_q):
            kws, budget = _extract_watch_keywords_and_budget(cleaned_q)
            if not kws:
                return {
                    "handled": True,
                    "route": "watchlist_clarify",
                    "reason_code": "watchlist_missing_item",
                    "lang": lang,
                    "reply_text": {
                        "bn": "🔍 কোন আইটেমটি এলে আপনাকে মেনশন করব? আইটেমের নাম বলুন (যেমন: Redmi মোবাইল)।",
                        "banglish": "🔍 Kon item-ta ele apnake mention korbo? Item-er nam bolun (jemon: Redmi mobile).",
                        "en": "🔍 Which item would you like me to watch for? Please mention the item name.",
                    }[lang],
                }
            inbox_asked = bool(_INBOX_QUESTION_RE.search(cleaned_q))
            expires_at = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
            # Dedupe existing watch by same user + overlapping keywords
            watchlists = [
                w
                for w in watchlists
                if not (int(w.get("user_id") or 0) == uid and set(w.get("keywords") or []).intersection(kws))
            ]
            entry = {
                "user_id": uid,
                "username": msg.sender_username,
                "display_name": msg.sender_display_name,
                "keywords": kws,
                "label": " ".join(kws[:3]).title(),
                "budget": budget,
                "expires_at": expires_at,
            }
            watchlists.append(entry)
            await self._save_watchlists(gid, profile, watchlists)
            label_s = entry["label"]
            budget_bn = f" (বাজেট ~{_format_money(budget)} টাকা)" if budget else ""
            budget_bl = f" (budget ~{_format_money(budget)} taka)" if budget else ""
            inbox_note_bn = "নিরাপত্তার জন্য ইনবক্সে ডিল করা হয় না, তবে " if inbox_asked else ""
            inbox_note_bl = "Security-r jonno inbox-e deal hoy na, tobe " if inbox_asked else ""
            inbox_note_en = "Deals stay in this group (never inbox), so " if inbox_asked else ""
            reply = {
                "bn": f"✅ ঠিক আছে, {inbox_note_bn}{label_s}{budget_bn} বিক্রির পোস্ট এলে এই গ্রুপেই আপনাকে মেনশন করব।",
                "banglish": f"✅ Thik ache, {inbox_note_bl}{label_s}{budget_bl} bikrir post ele ei group-ei apnake mention korbo.",
                "en": f"✅ Got it! {inbox_note_en}I'll mention you right here in this group if a {label_s} listing appears.",
            }[lang]
            return {
                "handled": True,
                "route": "watchlist_created",
                "reason_code": "watchlist_created",
                "watchlist_entry": entry,
                "inbox_redirected": inbox_asked,
                "lang": lang,
                "reply_text": sanitize_user_reply(reply),
            }

        # D. Availability Question ("এখানে কি কোন মোবাইল পাওয়া যাবে আমি কিনতে চাই")
        if _AVAILABILITY_ASK_RE.search(cleaned_q):
            kws, budget = _extract_watch_keywords_and_budget(cleaned_q)
            listings = list(self._recent_listings.get(gid) or [])
            matches = [
                lst
                for lst in listings
                if any(k in str(lst.get("text") or "").lower() for k in kws)
            ] if kws else []
            if matches:
                top = matches[-1]
                reply = {
                    "bn": f"🔎 সাম্প্রতিক গ্রুপ পোস্টে একটি ম্যাচ পাওয়া গেছে:\n• বিক্রেতা: {top['seller_tag']}\n• পোস্ট: {top['text'][:140]}\nডিল করতে চাইলে তার মেসেজে Reply দিয়ে বা নাম বলে জানান।",
                    "banglish": f"🔎 Recent group post-e ekta match pawa geche:\n• Seller: {top['seller_tag']}\n• Post: {top['text'][:140]}\nDeal korte chaile tar message-e Reply din.",
                    "en": f"🔎 I found a recent listing in this group:\n• Seller: {top['seller_tag']}\n• Post: {top['text'][:140]}\nReply to their post if you want to start an Escrow deal.",
                }[lang]
            else:
                item_lbl = " ".join(kws[:2]) if kws else "এই আইটেম"
                reply = {
                    "bn": f"🔎 এই মুহূর্তে গ্রুপে {item_lbl}-এর কোনো চলমান বিক্রির পোস্ট চোখে পড়েনি। আপনি চাইলে আমি ওয়াচলিস্টে রেখে দিতে পারি — শুধু বলুন '{item_lbl} বিক্রি হলে আমাকে মেনশন করিও', পোস্ট এলেই এই গ্রুপে ট্যাগ করব।",
                    "banglish": f"🔎 Ei muhurte group-e {item_lbl}-er kono active sell post dekhi ni. Chaile watchlist-e rakhte pari — bolun '{item_lbl} sell hole amake mention korio', post elei ei group-e tag korbo.",
                    "en": f"🔎 I haven't seen an active listing for {item_lbl} in this group right now. Tell me to watch for it and I'll mention you in this group as soon as someone posts one!",
                }[lang]
            return {"handled": True, "route": "availability_check", "reason_code": "availability_check", "matches_found": len(matches), "lang": lang, "reply_text": sanitize_user_reply(reply)}

        # E. New Sale Listing -> record listing & notify matching watchlists (deduped, 1 mention per listing!)
        if _SALE_LISTING_RE.search(cleaned_q):
            listing_kws, price_val = _extract_watch_keywords_and_budget(cleaned_q)
            rec = {
                "seller_id": uid,
                "seller_tag": user_tag,
                "text": cleaned_q[:200],
                "price": price_val,
                "keywords": listing_kws,
            }
            lst_buf = self._recent_listings.setdefault(gid, [])
            lst_buf.append(rec)
            if len(lst_buf) > 25:
                del lst_buf[:-25]

            matched_users: list[str] = []
            dedupe_sig = f"{uid}:{'-'.join(sorted(listing_kws[:3]))}"
            for w in watchlists:
                w_uid = int(w.get("user_id") or 0)
                if w_uid == uid:
                    continue
                w_kws = set(w.get("keywords") or [])
                if not w_kws.intersection(listing_kws):
                    continue
                if w.get("budget") and price_val and price_val > float(w["budget"]) * 1.15:
                    continue
                dkey = (gid, w_uid, dedupe_sig)
                if dkey in self._watchlist_notified_keys:
                    continue
                self._watchlist_notified_keys.add(dkey)
                matched_users.append(format_user_mention(w_uid, w.get("username"), w.get("display_name")))

            if matched_users:
                tags = ", ".join(matched_users[:5])
                price_part = f" | দাম: {_format_money(price_val)} টাকা" if price_val else ""
                reply = (
                    f"🔔 ওয়াচলিস্ট ম্যাচ! {tags}\n"
                    f"• বিক্রেতা: {user_tag}{price_part}\n"
                    f"• পোস্ট: {cleaned_q[:140]}\n"
                    f"নিরাপদ Escrow ডিল করতে চাইলে এই গ্রুপেই বলুন (ইনবক্সে নয়)।"
                )
                return {
                    "handled": True,
                    "route": "watchlist_match_notified",
                    "reason_code": "watchlist_match_notified",
                    "matched_count": len(matched_users),
                    "lang": "bn",
                    "reply_text": sanitize_user_reply(reply),
                }
            # No watchlist match -> stay silent on ordinary sale posts
            return {"handled": False, "route": "sale_listing_recorded", "reason_code": "no_watchlist_match", "reply_text": ""}

        return None

    # ------------------------------------------------------------------
    # 5. Natural-Language Rule Teaching (Clean Prefix Stripping + Versioning)
    # ------------------------------------------------------------------

    async def _apply_natural_rule_change(
        self,
        *,
        msg: GroupAgentMessage,
        profile: dict[str, Any],
        lang: str,
    ) -> dict[str, Any]:
        """Allow ONLY verified non-anonymous Owner/Admin to teach/change this group's rules in natural language."""
        gid = int(msg.group_chat_id)
        gname = profile.get("group_title") or msg.group_title or f"Group {gid}"

        if is_anonymous_admin_actor(
            user_id=msg.sender_id,
            sender_chat_id=msg.sender_chat_id,
            chat_id=gid,
            username=msg.sender_username,
        ):
            await self._audit(0, "anonymous_admin", "anonymous_admin_rule_change_blocked", gid, {"reason_code": "anonymous_admin_blocked"})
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

        allowed, role = await self._is_verified_group_manager(msg, profile)
        if not allowed:
            await self._audit(int(msg.sender_id or 0), "member", "member_rule_change_refused", gid, {"reason_code": "permission_denied"})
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

        # Strip instruction prefixes ("mone rakho", "ekhan theke", "rule holo", etc.)!
        clean_rule = clean_rule_instruction(msg.text, self.bot_username)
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
        self._append_group_memory(gid, f"Rule v{new_version}: {clean_rule}")
        await self._audit(int(msg.sender_id), role, "group_agent_rule_updated", gid, {"version": new_version, "summary": clean_rule[:200]})

        if self.notifier is not None:
            admin_ids, admin_unames = self._get_group_admin_ids_and_usernames(profile)
            if admin_ids:
                actor_tag = format_user_mention(msg.sender_id, msg.sender_username, msg.sender_display_name)
                await self.notifier.notify_admins(
                    group_chat_id=gid,
                    group_title=gname,
                    event_type="rule_updated",
                    target_admin_ids=admin_ids,
                    admin_usernames=admin_unames,
                    lang=lang,
                    message_text=AdminNotificationService.format_admin_change_dm(
                        group_title=gname,
                        actor_tag=actor_tag,
                        action_summary=f"নতুন নিয়ম (v{new_version}): {clean_rule}",
                    ),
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
            "saved_rule": clean_rule,
            "profile": updated,
            "lang": lang,
            "reply_text": sanitize_user_reply(confirmations[lang]),
        }

    def _build_group_rules_fallback(self, profile: dict[str, Any], lang: str, *, include_fee: bool = False) -> str:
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
            lines = [f"📜 {title}-এর নিয়মাবলি:"]
            if rules_text:
                lines.append(rules_text)
            elif custom:
                lines.extend(f"• {r}" for r in custom)
            else:
                lines.append("• সব Escrow ডিল ও টাকা-পয়সার কথা শুধুমাত্র এই গ্রুপেই হবে।")
            if inbox_pol == "prohibited" and "ইনবক্স" not in rules_text and "inbox" not in rules_text.lower():
                lines.append("• ইনবক্স/DM-এ ডিল নিষেধ — নিরাপদ ডিলের জন্য গ্রুপেই এডমিনের মাধ্যমে করুন।")
            if include_fee:
                lines.append(f"• Escrow ফি: {fee_note}")
            return sanitize_user_reply("\n".join(lines))

        if lang == "banglish":
            lines = [f"📜 {title}-er rules:"]
            if rules_text:
                lines.append(rules_text)
            elif custom:
                lines.extend(f"• {r}" for r in custom)
            else:
                lines.append("• Shob Escrow deal ar takar kotha shudhu ei group-ei hobe.")
            if inbox_pol == "prohibited" and "inbox" not in rules_text.lower():
                lines.append("• Inbox/DM-e deal nishedh — safe deal-er jonno group-ei admin-er madhyome koro.")
            if include_fee:
                lines.append(f"• Escrow fee: {fee_note}")
            return sanitize_user_reply("\n".join(lines))

        lines = [f"📜 Rules for {title}:"]
        if rules_text:
            lines.append(rules_text)
        elif custom:
            lines.extend(f"• {r}" for r in custom)
        else:
            lines.append("• All Escrow deals and payment communication stay inside this group only.")
        if inbox_pol == "prohibited" and "inbox" not in rules_text.lower():
            lines.append("• Inbox/DM deals are prohibited — use in-group Escrow with an admin.")
        if include_fee:
            lines.append(f"• Escrow fee: {fee_note}")
        return sanitize_user_reply("\n".join(lines))

    def _build_identity_reply(self, profile: dict[str, Any], lang: str) -> str:
        """Role-specific buy-sell escrow medium identity tailored to THIS group's real name (no generic boilerplate!)."""
        gname = profile.get("group_title") or "এই গ্রুপ"
        if lang == "bn":
            return (
                f"আমি NexaPilot, এই {gname} গ্রুপের buy-sell escrow মাধ্যম/এজেন্ট। "
                f"আমি ক্রেতা ও বিক্রেতার ডিল গ্রুপের ভিতরে নিরাপদে করতে সাহায্য করি: ডিলের তথ্য ঠিক করা, "
                f"অ্যাডমিনের মাধ্যমে টাকা ধরে রাখার হিসাব রাখা, ফি বোঝানো, পেমেন্ট কনফার্মের ধাপ জানানো, "
                f"আর গ্রুপের নিয়ম অনুযায়ী সাহায্য করা। (টাকা সরাসরি ভেরিফাইড হিউম্যান অ্যাডমিন ধরে রাখেন, আমি পুরো প্রক্রিয়া ও হিসাব সমন্বয় করি।)"
            )
        if lang == "banglish":
            return (
                f"Ami NexaPilot, ei {gname} group-er buy-sell escrow medium/agent. "
                f"Ami buyer-seller-er deal group-er bhitore safe-bhabe korte help kori: deal-er info thik kora, "
                f"admin-er madhyome taka dhore rakhar hisab, fee bojhaano, payment confirm-er step, "
                f"ar group-er rules onujayi help kora. (Taka verified human admin dhore rakhen, ami puro process ar accounting coordinate kori.)"
            )
        return (
            f"I'm NexaPilot, the buy-sell escrow agent for {gname}. "
            f"I help buyers and sellers complete safe deals inside this group: organizing deal details, "
            f"coordinating verified human-admin escrow holding and accounting, explaining exact fees, "
            f"guiding payment verification steps, and helping with this group's rules."
        )

    # ------------------------------------------------------------------
    # 6. 7-Layer Master Prompt Builder + Context Budget + 413 Retry
    # ------------------------------------------------------------------

    def build_layered_prompt(
        self,
        *,
        msg: GroupAgentMessage,
        profile: dict[str, Any],
        lang: str,
        route: str,
        human_facts: list[str],
        compact_mode: bool = False,
    ) -> tuple[str, str, dict[str, Any]]:
        """
        Build the 7-layer per-group master prompt with strict context budget & zero internal-field leaks:
          Layer 1: Core identity & safety (fixed)
          Layer 2: Group profile (isolated per group, includes real group name)
          Layer 3: Relevant group rules & knowledge (isolated, versioned)
          Layer 4: Live state (compact, only when relevant)
          Layer 5: Recent history (bounded; omitted for simple identity/fee/rules or compact_mode)
          Layer 6: Long-term memory summary (capped per group)
          Layer 7: Current user message & output language/style instruction
        """
        gid = int(msg.group_chat_id)
        gname = profile.get("group_title") or msg.group_title or "This Group"
        structured = profile.get("structured_rules") or {}

        lang_instruction = {
            "bn": "Reply strictly in natural, warm, concise Bengali script (বাংলা).",
            "banglish": "Reply strictly in natural, warm, concise Banglish (Romanized Bengali, e.g. 'Ei group e...').",
            "en": "Reply strictly in natural, warm, concise English.",
        }[lang]

        # Layer 1: Core Identity & Safety (fixed)
        layer1_core = (
            "LAYER 1 [CORE IDENTITY & SAFETY]:\n"
            f"You are NexaPilot, the buy-sell escrow medium/agent for the Telegram group '{gname}'. "
            "Human escrow admins hold funds; you coordinate the deal workflow, accounting, rules, and Q&A. "
            "STRICT RULES: "
            "(1) Answer the user's exact question FIRST in 2-5 complete sentences. "
            "(2) NEVER repeat 'escrow is enabled' or admin counts unless asked or directly relevant. "
            "(3) NEVER print internal variable/field names (like snake_case keys) or literal markdown like ** or ```. "
            "(4) Copy all numbers, fees, amounts, and Deal IDs verbatim; never invent facts or listings. "
            "(5) Public deal flow stays in the group; payments are NEVER auto-approved from 'ck' or screenshots; "
            "admin notifications go to admin DM only; never ask for numeric IDs, PINs, passwords, or OTPs."
        )

        # Layer 2: Group Profile (isolated per group, human-readable only!)
        owner_entry = self._get_group_owner_entry(profile)
        owner_str = _format_admin_label(owner_entry) if owner_entry else "Not synced"
        tg_adm_count = len(profile.get("telegram_admins") or [])
        layer2_profile = (
            f"LAYER 2 [GROUP PROFILE]:\n"
            f"Group Name: {gname} | Purpose: {profile.get('purpose') or 'buy_sell'} | "
            f"Group Owner: {owner_str} | Synced Telegram Admins: {tg_adm_count} | "
            f"Wallet Display: Masked (last 3 digits only)."
        )

        # Layer 3: Group Rules & Knowledge (relevant rules only, isolated to THIS group)
        custom_rules = list(structured.get("custom_rules") or [])
        rules_snippet = "; ".join(custom_rules[-8:]) if custom_rules else str(profile.get("rules_text") or "Standard safe group-only deals.")[:400]
        if compact_mode:
            rules_snippet = rules_snippet[:220]
        layer3_rules = f"LAYER 3 [GROUP RULES]:\n{mask_wallets_in_text(rules_snippet)}"

        # Layer 4: Live State (deterministic, compact, ONLY when relevant)
        facts_lines = [mask_wallets_in_text(str(f)) for f in (human_facts or []) if f]
        layer4_state = (
            "LAYER 4 [LIVE FACTS]:\n" + "\n".join(f"- {f}" for f in facts_lines[:8])
            if facts_lines
            else "LAYER 4 [LIVE FACTS]: None."
        )

        # Simple routes (identity, fee, rules) do NOT send large history!
        is_simple_route = route in ("identity", "fee_exact_calc", "group_rules", "inbox_policy")
        truncated_reason = "none"

        # Layer 5: Recent History (bounded by message count AND char budget)
        hist_lines: list[str] = []
        if not compact_mode and not is_simple_route:
            char_used = 0
            recent_slice = list(msg.recent_messages or [])[-self.max_history_messages:]
            for rm in reversed(recent_slice):
                txt_r = mask_wallets_in_text(str(rm.get("text") or "").strip())
                if not txt_r or _INTERNAL_FIELD_RE.search(txt_r):
                    continue
                line = f"{rm.get('username') or 'member'}: {txt_r[:140]}"
                if char_used + len(line) > self.max_history_chars:
                    truncated_reason = "history_char_budget"
                    break
                hist_lines.append(line)
                char_used += len(line) + 1
            hist_lines.reverse()
        elif compact_mode:
            truncated_reason = "compact_retry_no_history"
        layer5_history = (
            "LAYER 5 [RECENT CHAT]:\n" + "\n".join(hist_lines)
            if hist_lines
            else "LAYER 5 [RECENT CHAT]: (omitted for compact context)"
        )

        # Layer 6: Long-Term Memory Summary (compact per-group summary)
        mem_items = list(self._group_memory_summary.get(gid) or [])
        mem_text = "; ".join(mem_items[-6:])[: self.max_summary_chars] if (mem_items and not compact_mode) else ""
        layer6_memory = f"LAYER 6 [GROUP MEMORY]:\n{mem_text}" if mem_text else "LAYER 6 [GROUP MEMORY]: None."

        # Layer 7: Current User Message & Output Instruction
        layer7_user = (
            f"LAYER 7 [CURRENT REQUEST]:\n"
            f"Route: {route} | Output Style: {lang_instruction} End with a complete sentence.\n"
            f"User Message: {mask_wallets_in_text(msg.text)}"
        )

        system_prompt = f"{layer1_core}\n\n{layer2_profile}"
        user_prompt = f"{layer3_rules}\n\n{layer4_state}\n\n{layer5_history}\n\n{layer6_memory}\n\n{layer7_user}"

        # Enforce hard total prompt char cap by dropping oldest history / memory FIRST (NEVER Layer 1, 2, 4, or 7!)
        total_chars = len(system_prompt) + len(user_prompt)
        if total_chars > self.max_prompt_chars:
            truncated_reason = "total_budget_trimmed_history"
            user_prompt = f"{layer3_rules[:350]}\n\n{layer4_state}\n\n{layer7_user}"
            total_chars = len(system_prompt) + len(user_prompt)

        budget_stats = {
            "prompt_chars": total_chars,
            "est_tokens": max(1, total_chars // 4),
            "history_count": len(hist_lines),
            "compact_mode": compact_mode,
            "truncated_reason": truncated_reason,
        }
        return system_prompt, user_prompt, budget_stats

    async def _ask_groq_brain(
        self,
        *,
        msg: GroupAgentMessage,
        profile: dict[str, Any],
        lang: str,
        route: str,
        human_facts: list[str],
        fallback_text: str,
        required_tokens: list[str] | None = None,
    ) -> tuple[str, bool, dict[str, Any]]:
        """
        Route through server-side Groq AIProxyPool using the 7-layer prompt + context budget.
        - Retries ONCE with compact_mode=True on 413 / token-limit / rate-limit errors.
        - Post-checks for markdown artifacts, internal field leaks, incomplete currency, and truncation.
        - NEVER goes silent (always returns clean fallback_text if needed).
        """
        clean_fallback = sanitize_user_reply(fallback_text)
        if self.proxy_pool is None:
            return clean_fallback, False, {"prompt_chars": 0, "est_tokens": 0, "retried_compact": False}

        retried_compact = False
        last_stats: dict[str, Any] = {}

        for attempt in (0, 1):
            compact = attempt == 1
            sys_p, usr_p, stats = self.build_layered_prompt(
                msg=msg,
                profile=profile,
                lang=lang,
                route=route,
                human_facts=human_facts,
                compact_mode=compact,
            )
            last_stats = stats
            try:
                resp = await self.proxy_pool.chat_completion(
                    messages=[
                        {"role": "system", "content": sys_p},
                        {"role": "user", "content": usr_p},
                    ],
                    temperature=0.32,
                    max_tokens=420,
                )
                choices = (resp or {}).get("choices") or []
                raw_content = str(((choices[0].get("message") or {}).get("content")) or "").strip() if choices else ""
                if not raw_content:
                    return clean_fallback, False, {**last_stats, "retried_compact": retried_compact}

                content = sanitize_user_reply(raw_content)

                # Reject truncated replies or internal-field leaks!
                if is_reply_truncated_or_leaked(content):
                    logger.warning("[GROUP_AGENT] Rejected truncated/leaked LLM reply (route=%s)", route)
                    return clean_fallback, False, {**last_stats, "retried_compact": retried_compact}

                # Exact-number / required-token guardrail
                for tok in (required_tokens or []):
                    if tok and str(tok) not in content:
                        logger.warning("[GROUP_AGENT] Guardrail rejected LLM output missing exact token=%s", tok)
                        return clean_fallback, False, {**last_stats, "retried_compact": retried_compact}

                return content, True, {**last_stats, "retried_compact": retried_compact}
            except Exception as exc:
                err_low = str(exc).lower()
                is_size_or_limit = any(k in err_low for k in ("413", "too large", "token", "tpm", "rate_limit", "rate limit", "context"))
                if attempt == 0 and is_size_or_limit:
                    retried_compact = True
                    logger.warning("[GROUP_AGENT] 413/limit error (group=%s), retrying once with compact context: %s", msg.group_chat_id, exc)
                    continue
                logger.warning("[GROUP_AGENT] Groq brain fallback (group=%s): %s", msg.group_chat_id, exc)
                return clean_fallback, False, {**last_stats, "retried_compact": retried_compact}

        return clean_fallback, False, {**last_stats, "retried_compact": retried_compact}

    # ------------------------------------------------------------------
    # Main Entrypoint
    # ------------------------------------------------------------------

    async def handle_message(
        self, msg: GroupAgentMessage, *, now_ts: float | None = None
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        ts = now_ts if now_ts is not None else t0
        gid = int(msg.group_chat_id)
        if gid >= 0:
            return {"handled": False, "route": "not_group", "reply_text": ""}

        trigger = self.check_trigger(msg, now_ts=ts)
        if not trigger.should_respond:
            return {"handled": False, "route": "silent", "reason_code": trigger.reason_code, "reply_text": ""}

        lang = detect_user_language(msg.text)
        profile = await self.sync_group_admins(
            gid, force=False, group_title=msg.group_title, group_username=msg.group_username, now_ts=ts
        )
        cleaned_q = _strip_agent_addressing(msg.text, self.bot_username)

        # 1. Sale-listing proactive watchlist check (stays silent if no watchlist matches!)
        if trigger.reason_code == "sale_listing_watch_check":
            wl_res = await self._handle_watchlist_or_availability(msg=msg, profile=profile, cleaned_q=cleaned_q, lang=lang)
            if wl_res is not None:
                return wl_res
            return {"handled": False, "route": "silent", "reason_code": "no_watchlist_match", "reply_text": ""}

        # 2. Admin / Owner Discovery Queries ("group er owner ke?", "মালিক কে", "admin kara?", "tumi ki admin?", "ami ki admin?")
        if _ADMIN_ROLE_QUERY_RE.search(cleaned_q):
            res = await self._handle_admin_role_query(msg=msg, profile=profile, cleaned_q=cleaned_q, lang=lang)
            self._log_telemetry(gid, msg.sender_id, res["route"], lang, t0, res["reason_code"])
            return res

        # 3. Owner-Master Natural-Language Admin Management (add/remove/limit/status + "একে এডমিন দাওতো" / "থেকে অ্যাডমিন দাও")
        if (
            _ADMIN_ADD_RE.search(cleaned_q)
            or _ADMIN_REMOVE_RE.search(cleaned_q)
            or _ADMIN_LIMIT_RE.search(cleaned_q)
            or _ADMIN_STATUS_RE.search(cleaned_q)
        ):
            res = await self._handle_owner_admin_management(msg=msg, profile=profile, cleaned_q=cleaned_q, lang=lang)
            self._log_telemetry(gid, msg.sender_id, res["route"], lang, t0, res["reason_code"])
            return res

        # 4. Natural-Language Moderation (ban/kick/mute/warn/unmute/unban/delete)
        mod_action = self._detect_moderation_action(cleaned_q)
        if mod_action is not None:
            res = await self._handle_natural_moderation(
                msg=msg, profile=profile, cleaned_q=cleaned_q, action=mod_action, lang=lang
            )
            self._log_telemetry(gid, msg.sender_id, res["route"], lang, t0, res["reason_code"])
            return res

        # 5. Natural-language rule change / teaching (ONLY when addressed)
        if trigger.addressed and _RULE_CHANGE_RE.search(cleaned_q) and not _RULE_VIEW_RE.search(cleaned_q):
            res = await self._apply_natural_rule_change(msg=msg, profile=profile, lang=lang)
            self._log_telemetry(gid, msg.sender_id, res["route"], lang, t0, res["reason_code"])
            return res

        # 6. Rate limiting (never silent when directly addressed — friendly brief wait message!)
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

        if msg.sender_id is not None:
            self._active_convo[(gid, int(msg.sender_id))] = ts

        # 7. Buy-Request / Watchlist / Availability
        wl_res = await self._handle_watchlist_or_availability(msg=msg, profile=profile, cleaned_q=cleaned_q, lang=lang)
        if wl_res is not None:
            self._log_telemetry(gid, msg.sender_id, wl_res["route"], lang, t0, wl_res["reason_code"])
            return wl_res

        # 8. Unclear/empty addressed message ("Nexa" alone) -> one short clarifying question, NEVER silence!
        if trigger.addressed and len(cleaned_q) < 2:
            clar = {
                "bn": "👋 হ্যাঁ বলুন! গ্রুপের নিয়ম, Escrow ডিল, ফি অথবা অন্য কিছু জানতে চাইলে সরাসরি জিজ্ঞেস করুন।",
                "banglish": "👋 Haa bolo! Group-er rules, Escrow deal, fee ba onno kichu jante chaile sorasori jiggesh koro.",
                "en": "👋 Yes! Ask me anything about this group's rules, Escrow deals, fees, or general help.",
            }[lang]
            self._log_telemetry(gid, msg.sender_id, "clarify_addressed", lang, t0, "addressed_empty")
            return {"handled": True, "route": "clarify_addressed", "reason_code": "addressed_empty", "lang": lang, "reply_text": clar}

        # 9. Payment approve attempt via AI -> STRICT NO AUTO-APPROVE!
        if _APPROVE_PAYMENT_ASK_RE.search(cleaned_q):
            no_auto = {
                "bn": (
                    "🛡️ নিরাপত্তার জন্য আমি কখনো নিজে থেকে পেমেন্ট Approve করি না (শুধু 'ck' বা স্ক্রিনশটে নয়)।\n"
                    "অনুগ্রহ করে এই গ্রুপেই আপনার সঠিক bKash/Nagad TrxID দিন — নির্ধারিত এডমিন যাচাই করে নিজে Approve বাটনে চাপবেন।"
                ),
                "banglish": (
                    "🛡️ Security-r jonno ami kokhono nije theke payment Approve kori na ('ck' ba screenshot dekhe noy).\n"
                    "Please ei group-ei tomar exact bKash/Nagad TrxID dao — assigned admin check kore nije Approve button press korben."
                ),
                "en": (
                    "🛡️ For safety, I never auto-approve payments from 'ck' or screenshots.\n"
                    "Please post your exact bKash/Nagad TrxID in this group — the assigned human admin will verify and tap Approve."
                ),
            }[lang]
            reply, used_groq, stats = await self._ask_groq_brain(
                msg=msg,
                profile=profile,
                lang=lang,
                route="payment_no_auto_approve",
                human_facts=["Auto-approval is strictly disabled. The buyer must post their exact TrxID in this group for the assigned human admin to verify and tap Approve."],
                fallback_text=no_auto,
                required_tokens=["TrxID"],
            )
            self._log_telemetry(gid, msg.sender_id, "payment_no_auto_approve", lang, t0, "no_auto_approve_enforced", stats)
            return {
                "handled": True,
                "route": "payment_no_auto_approve",
                "reason_code": "no_auto_approve_enforced",
                "auto_approved": False,
                "used_groq": used_groq,
                "lang": lang,
                "reply_text": reply,
            }

        # 10. Exact System Fee Calculation Question (e.g. "5000 takar deal e fee koto?")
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
                            f"💰 {amt_s} টাকার Escrow ডিলে ফি হবে {fee_s} টাকা (BDT)।\n"
                            f"(নিয়ম: ১,০০০ টাকা পর্যন্ত নির্দিষ্ট ২০ টাকা, আর ১,০০০ টাকার উপরে ২%।)"
                        ),
                        "banglish": (
                            f"💰 {amt_s} takar Escrow deal-e fee hobe {fee_s} taka (BDT).\n"
                            f"(Rule: 1,000 taka porjonto fixed 20 taka, ar 1,000 takar upore 2%.)"
                        ),
                        "en": (
                            f"💰 For a {amt_s} BDT Escrow deal, the exact fee is {fee_s} BDT.\n"
                            f"(Slab: flat 20 BDT up to 1,000 BDT; 2% above 1,000 BDT.)"
                        ),
                    }[lang]
                    reply, used_groq, stats = await self._ask_groq_brain(
                        msg=msg,
                        profile=profile,
                        lang=lang,
                        route="fee_exact_calc",
                        human_facts=[
                            f"Deal amount: {amt_s} BDT.",
                            f"Exact escrow fee: {fee_s} BDT (flat 20 BDT up to 1000 BDT, 2% above 1000 BDT).",
                        ],
                        fallback_text=fallback_fee,
                        required_tokens=[amt_s, fee_s],
                    )
                    self._log_telemetry(gid, msg.sender_id, "fee_exact_calc", lang, t0, "fee_calculated", stats)
                    return {
                        "handled": True,
                        "route": "fee_exact_calc",
                        "reason_code": "fee_calculated",
                        "exact_fee": fee,
                        "used_groq": used_groq,
                        "lang": lang,
                        "reply_text": reply,
                    }

        # 11. Short-TTL per-group cache for read-only rules/FAQ/identity queries
        cache_key = (gid, int(profile.get("rules_version") or 1), f"{lang}:{cleaned_q.lower()[:120]}")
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

        # 12. Group Rules / Inbox Policy / Identity / General Q&A via 7-Layer Groq Brain + Graceful Fallback
        structured = profile.get("structured_rules") or {}
        human_facts: list[str] = []
        req_tokens: list[str] = []

        if _RULE_VIEW_RE.search(cleaned_q):
            fallback = self._build_group_rules_fallback(profile, lang, include_fee=False)
            route = "group_rules"
            human_facts.append("Share ONLY this group's rules cleanly in the user's language. Do not add unasked fee or admin counts.")
        elif _INBOX_QUESTION_RE.search(cleaned_q):
            inbox_pol = structured.get("inbox_deal_policy", "prohibited")
            if inbox_pol == "prohibited":
                fallback = {
                    "bn": "⚠️ এই গ্রুপে ইনবক্স/DM-এ ডিল নিষেধ। নিরাপদ লেনদেনের জন্য সব ডিল এই গ্রুপেই এডমিনের মাধ্যমে করুন।",
                    "banglish": "⚠️ Ei group-e inbox/DM-e deal nishedh. Safe deal-er jonno shob deal ei group-ei admin-er madhyome koro.",
                    "en": "⚠️ Inbox/DM deals are prohibited in this group. Please do all deals inside this group via an Escrow admin.",
                }[lang]
                human_facts.append("Inbox/DM deals are prohibited in this group; all deals stay inside the group.")
            else:
                fallback = {
                    "bn": "ℹ️ নিরাপদ লেনদেনের জন্য এই গ্রুপেই ভেরিফাইড এডমিনের মাধ্যমে Escrow ডিল করার পরামর্শ দেওয়া হচ্ছে।",
                    "banglish": "ℹ️ Safe deal-er jonno ei group-ei verified admin-er madhyome Escrow deal korar poramorsho dewa hoy.",
                    "en": "ℹ️ For safety, we recommend completing deals inside this group with a verified Escrow admin.",
                }[lang]
                human_facts.append("In-group Escrow deals are strongly recommended for safety.")
            route = "inbox_policy"
        elif _IDENTITY_ASK_RE.search(cleaned_q):
            gname = profile.get("group_title") or msg.group_title or "এই গ্রুপ"
            fallback = self._build_identity_reply(profile, lang)
            route = "identity"
            human_facts.append(
                f"Introduce yourself as NexaPilot, the buy-sell escrow medium/agent for '{gname}'. "
                "Explain that human escrow admins hold funds while you coordinate deals, fees, payment steps, and group rules. "
                "Do not mention admin counts or 'escrow enabled' status."
            )
            req_tokens = ["NexaPilot", gname]
        elif _GROUP_HELP_TOPIC_RE.search(cleaned_q):
            fallback = self._build_group_rules_fallback(profile, lang, include_fee=True)
            route = "group_faq"
            human_facts.append("Escrow fee slab: flat 20 BDT up to 1000 BDT, 2% above 1000 BDT.")
        else:
            fallback = {
                "bn": "🙏 দুঃখিত, এই মুহূর্তে আমার AI ব্রেইন সাময়িকভাবে ব্যস্ত আছে। একটু পরে আবার জিজ্ঞেস করুন অথবা জরুরি বিষয়ে একজন এডমিনকে ট্যাগ করুন।",
                "banglish": "🙏 Sorry, ei muhurte amar AI brain ektu busy ache. Ektu pore abar jiggesh koro ba joruri hole ekjon admin-ke tag koro.",
                "en": "🙏 Sorry, my AI brain is temporarily busy right now. Please try again in a moment or tag a group admin if urgent.",
            }[lang]
            route = "general_qa"

        reply, used_groq, stats = await self._ask_groq_brain(
            msg=msg,
            profile=profile,
            lang=lang,
            route=route,
            human_facts=human_facts,
            fallback_text=fallback,
            required_tokens=req_tokens,
        )
        if route in ("group_rules", "inbox_policy", "group_faq", "identity"):
            self._faq_cache[cache_key] = (ts, reply)

        self._log_telemetry(
            gid, msg.sender_id, route, lang, t0, "groq_ok" if used_groq else "graceful_fallback", stats
        )
        return {
            "handled": True,
            "route": route,
            "reason_code": "groq_ok" if used_groq else "graceful_fallback",
            "used_groq": used_groq,
            "lang": lang,
            "budget_stats": stats,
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
        stats: dict[str, Any] | None = None,
    ) -> None:
        latency_ms = int((time.monotonic() - t0) * 1000)
        st = stats or {}
        logger.info(
            "[GROUP_AGENT] group=%s actor=%s route=%s lang=%s latency_ms=%d reason_code=%s est_tokens=%s truncated=%s",
            group_chat_id,
            actor_id,
            route,
            lang,
            latency_ms,
            reason_code,
            st.get("est_tokens", 0),
            st.get("truncated_reason", "none"),
        )
