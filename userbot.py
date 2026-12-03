from __future__ import annotations

import asyncio
import binascii
import logging
import os
import re
import struct
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

# Ensure an event loop exists before importing Pyrogram/Kurigram
# (protects Python 3.14+ environments where no default loop is set yet).
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from pyrogram import Client, filters, raw
from pyrogram.enums import ChatType, MessageEntityType, ParseMode, UserStatus
from pyrogram.errors import (
    AuthKeyDuplicated,
    AuthKeyInvalid,
    AuthKeyUnregistered,
    ChatWriteForbidden,
    FloodPremiumWait,
    FloodWait,
    RPCError,
    SessionExpired,
    SessionRevoked,
    SlowmodeWait,
    UserDeactivated,
    UserDeactivatedBan,
)
from pyrogram.handlers import MessageHandler, UserStatusHandler
from pyrogram.types import Message, MessageEntity, ReplyParameters, User
from supabase import Client as SupabaseClient
from supabase import create_client

logger = logging.getLogger("userbot")

# Centralized tuple of Telegram dead/logged-out/revoked session exceptions
DEAD_SESSION_ERRORS: tuple[type[BaseException], ...] = (
    AuthKeyUnregistered,
    AuthKeyInvalid,
    AuthKeyDuplicated,
    SessionRevoked,
    SessionExpired,
    UserDeactivated,
    UserDeactivatedBan,
)

TEMPLATE_ID_RE = re.compile(r"^TPL-[0-9A-F]{6}$")
CAMPAIGN_ID_RE = re.compile(r"^CMP-[0-9A-F]{6}$")
MENTION_COOLDOWN_SECONDS = 30.0
KEYWORD_COOLDOWN_SECONDS = 15.0
DEFAULT_OFFLINE_COOLDOWN_SECONDS = 300
MIN_OFFLINE_COOLDOWN_SECONDS = 10
MAX_OFFLINE_COOLDOWN_SECONDS = 86400
ONLINE_STATUS_CACHE_TTL_SECONDS = 20.0
CLIENT_SLEEP_THRESHOLD = 30
STARTUP_STAGGER_SECONDS = 1.0
TELEGRAM_SYSTEM_USER_IDS = frozenset({777000, 42777})

MIN_CAMPAIGN_DELAY_SECONDS = 5
MAX_CAMPAIGN_DELAY_SECONDS = 3600
ACCOUNT_SEND_PACE_SECONDS = 1.5
VALID_CAMPAIGN_MODES = frozenset({"buysell", "folder", "keywords", "folder_buysell"})
DEFAULT_BUYSELL_KEYWORDS: tuple[str, ...] = (
    "buy",
    "sell",
    "buysell",
    "buy/sell",
    "buy & sell",
    "buy and sell",
    "market",
    "marketplace",
    "shop",
    "store",
    "trade",
    "trading",
    "exchange",
    "deal",
    "deals",
    "bazar",
    "bazaar",
    "sale",
    "sales",
    "promo",
    "ads",
    "advert",
    "escrow",
    "vendor",
    "resell",
    "wholesale",
    "stock",
    "accounts",
    "service",
    "services",
    "crypto",
    "usdt",
    "p2p",
    "otc",
)

CLIENT_DEVICE_MODEL = os.environ.get("TG_DEVICE_MODEL", "Desktop")
CLIENT_SYSTEM_VERSION = os.environ.get("TG_SYSTEM_VERSION", "Linux")
CLIENT_APP_VERSION = os.environ.get("TG_APP_VERSION", "4.16.30")

_UNSET: Any = object()


def _matches_group_keywords(
    title: str | None, username: str | None, keywords: list[str] | tuple[str, ...]
) -> bool:
    """Match English buy/sell or custom keywords against group title/username without false positives."""
    haystack = f"{title or ''} {username or ''}".lower().strip()
    if not haystack or not keywords:
        return False
    for raw_kw in keywords:
        kw = str(raw_kw).strip().lower()
        if not kw:
            continue
        if len(kw) <= 4 and kw.isalnum():
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", haystack):
                return True
        else:
            if kw in haystack:
                return True
    return False


def _extract_peer_chat_id(peer: Any) -> int | None:
    """Convert raw Telegram InputPeerChannel/InputPeerChat into Pyrogram numeric chat_id."""
    if peer is None:
        return None
    channel_id = getattr(peer, "channel_id", None)
    if channel_id is not None:
        return int(f"-100{channel_id}")
    chat_id = getattr(peer, "chat_id", None)
    if chat_id is not None:
        return -int(chat_id)
    return None


def _extract_filter_title(raw_title: Any) -> str:
    """Extract plain folder title from str or Kurigram TextWithEntities."""
    if raw_title is None:
        return ""
    text = getattr(raw_title, "text", None)
    if isinstance(text, str):
        return text.strip()
    return str(raw_title).strip()


# ---------------------------------------------------------------------------
# Environment Configuration
# ---------------------------------------------------------------------------


def get_env_config() -> dict[str, Any]:
    """Read and validate required environment variables."""
    api_id_raw = os.environ.get("API_ID", "").strip()
    api_hash = os.environ.get("API_HASH", "").strip()
    supabase_url = os.environ.get("SUPABASE_URL", "").strip()
    supabase_key = os.environ.get("SUPABASE_KEY", "").strip()
    tz_name = os.environ.get("TIMEZONE", "Asia/Dhaka").strip() or "Asia/Dhaka"

    missing = [
        name
        for name, val in [
            ("API_ID", api_id_raw),
            ("API_HASH", api_hash),
            ("SUPABASE_URL", supabase_url),
            ("SUPABASE_KEY", supabase_key),
        ]
        if not val
    ]
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}"
        )

    try:
        api_id = int(api_id_raw)
    except ValueError as exc:
        raise RuntimeError("API_ID must be a valid integer") from exc

    try:
        tz = ZoneInfo(tz_name)
    except Exception as exc:
        raise RuntimeError(f"Invalid TIMEZONE '{tz_name}'") from exc

    return {
        "api_id": api_id,
        "api_hash": api_hash,
        "supabase_url": supabase_url,
        "supabase_key": supabase_key,
        "timezone": tz,
        "timezone_name": tz_name,
    }


# ---------------------------------------------------------------------------
# UTF-16 Offset & Premium Custom Emoji Serializer / Renderer
# ---------------------------------------------------------------------------


def utf16_len(text: str) -> int:
    """Return the exact UTF-16 code-unit length of a Python string (Telegram entity units)."""
    return len(text.encode("utf-16-le")) // 2


def serialize_entities_with_offset(
    full_text: str,
    entities: list[MessageEntity] | None,
    start_char_idx: int = 0,
) -> tuple[str, list[dict[str, Any]]]:
    """
    Slice `full_text[start_char_idx:]`, strip trailing whitespace, and shift all
    Telegram MessageEntity offsets by the exact UTF-16 length of the stripped prefix.
    """
    prefix = full_text[:start_char_idx]
    payload = full_text[start_char_idx:].rstrip()
    prefix_utf16 = utf16_len(prefix)
    payload_utf16 = utf16_len(payload)

    serialized: list[dict[str, Any]] = []
    if not entities or payload_utf16 == 0:
        return payload, serialized

    for entity in entities:
        new_offset = entity.offset - prefix_utf16
        new_length = entity.length

        # Skip entities entirely within the stripped command prefix
        if new_offset + new_length <= 0:
            continue

        # Clamp entities that partially overlap the boundary
        if new_offset < 0:
            new_length += new_offset
            new_offset = 0

        if new_offset >= payload_utf16:
            continue

        new_length = min(new_length, payload_utf16 - new_offset)
        if new_length <= 0:
            continue

        item: dict[str, Any] = {
            "type": entity.type.name,
            "offset": int(new_offset),
            "length": int(new_length),
        }
        if getattr(entity, "custom_emoji_id", None) is not None:
            item["custom_emoji_id"] = str(entity.custom_emoji_id)
        if getattr(entity, "url", None):
            item["url"] = str(entity.url)
        if getattr(entity, "language", None):
            item["language"] = str(entity.language)
        if getattr(entity, "expandable", None) is not None:
            item["expandable"] = bool(entity.expandable)
        if getattr(entity, "unix_time", None) is not None:
            item["unix_time"] = int(entity.unix_time)
        if getattr(entity, "date_time_format", None):
            item["date_time_format"] = str(entity.date_time_format)

        serialized.append(item)

    return payload, serialized


def deserialize_entities(entities_json: list[dict[str, Any]] | None) -> list[MessageEntity]:
    """Reconstruct Kurigram/Pyrogram MessageEntity objects (including Premium Custom Emojis)."""
    if not entities_json:
        return []

    unknown_type = getattr(MessageEntityType, "UNKNOWN", None)
    result: list[MessageEntity] = []
    for raw in entities_json:
        type_name = raw.get("type")
        if not type_name or not hasattr(MessageEntityType, type_name):
            continue

        entity_type = getattr(MessageEntityType, type_name)
        # TEXT_MENTION requires a live User object; UNKNOWN cannot be sent
        if entity_type == MessageEntityType.TEXT_MENTION or (
            unknown_type is not None and entity_type == unknown_type
        ):
            continue

        kwargs: dict[str, Any] = {
            "type": entity_type,
            "offset": int(raw["offset"]),
            "length": int(raw["length"]),
        }
        if raw.get("custom_emoji_id") is not None:
            kwargs["custom_emoji_id"] = str(raw["custom_emoji_id"])
        if raw.get("url"):
            kwargs["url"] = str(raw["url"])
        if raw.get("language"):
            kwargs["language"] = str(raw["language"])
        if raw.get("expandable") is not None:
            kwargs["expandable"] = bool(raw["expandable"])
        if raw.get("unix_time") is not None:
            kwargs["unix_time"] = int(raw["unix_time"])
        if raw.get("date_time_format"):
            kwargs["date_time_format"] = str(raw["date_time_format"])

        result.append(MessageEntity(**kwargs))

    return result


def count_custom_emojis(entities_json: list[dict[str, Any]] | None) -> int:
    """Count how many CUSTOM_EMOJI entities exist in a serialized entity list."""
    if not entities_json:
        return 0
    return sum(1 for e in entities_json if e.get("type") == "CUSTOM_EMOJI")


def extract_custom_emoji_ids(entities_json: list[dict[str, Any]] | None) -> list[str]:
    """Return all extracted custom_emoji_id values (as strings) from serialized entities."""
    if not entities_json:
        return []
    return [
        str(e["custom_emoji_id"])
        for e in entities_json
        if e.get("type") == "CUSTOM_EMOJI" and e.get("custom_emoji_id") is not None
    ]


def find_payload_start(full_text: str, cmd_end_idx: int) -> int:
    """Find the first non-whitespace index after a command token."""
    idx = cmd_end_idx
    length = len(full_text)
    while idx < length and full_text[idx].isspace():
        idx += 1
    return idx


async def send_template_message(
    client: Client,
    chat_id: int | str,
    template: dict[str, Any],
    reply_to_message_id: int | None = None,
) -> Message | None:
    """Send a saved template with ParseMode.DISABLED so all Premium Custom Emojis render natively."""
    text = template.get("text", "")
    entities = deserialize_entities(template.get("entities_json"))
    reply_params = (
        ReplyParameters(message_id=reply_to_message_id)
        if reply_to_message_id is not None
        else None
    )
    try:
        return await client.send_message(
            chat_id=chat_id,
            text=text,
            entities=entities or None,
            parse_mode=ParseMode.DISABLED,
            reply_parameters=reply_params,
        )
    except (FloodWait, FloodPremiumWait) as exc:
        wait_s = getattr(exc, "seconds", None) or getattr(exc, "value", 0)
        logger.warning(
            "FloodWait (%ss) while sending template %s to chat %s",
            wait_s,
            template.get("id"),
            chat_id,
        )
        return None
    except RPCError as exc:
        logger.error(
            "Telegram RPCError while sending template %s to chat %s: %s",
            template.get("id"),
            chat_id,
            exc,
        )
        return None


# ---------------------------------------------------------------------------
# Supabase Database Wrapper (Async-Safe via asyncio.to_thread)
# ---------------------------------------------------------------------------


class SupabaseStore:
    """Non-blocking wrapper around the official synchronous Supabase Python client."""

    def __init__(self, url: str, key: str) -> None:
        self._client: SupabaseClient = create_client(url, key)

    async def _run(self, fn: Any) -> Any:
        return await asyncio.to_thread(fn)

    # -- user_sessions --

    async def upsert_user_session(
        self,
        telegram_user_id: int,
        phone_number: str | None,
        username: str | None,
        session_string: str,
        is_active: bool = True,
        owner_user_id: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "telegram_user_id": telegram_user_id,
            "phone_number": phone_number,
            "username": username,
            "session_string": session_string,
            "is_active": is_active,
        }
        if owner_user_id is not None:
            payload["owner_user_id"] = owner_user_id
        res = await self._run(
            lambda: self._client.table("user_sessions")
            .upsert(payload, on_conflict="telegram_user_id")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def get_active_sessions(self) -> list[dict[str, Any]]:
        res = await self._run(
            lambda: self._client.table("user_sessions")
            .select("*")
            .eq("is_active", True)
            .execute()
        )
        return res.data or []

    async def get_user_session(self, telegram_user_id: int) -> dict[str, Any] | None:
        res = await self._run(
            lambda: self._client.table("user_sessions")
            .select("*")
            .eq("telegram_user_id", telegram_user_id)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def set_user_active(self, telegram_user_id: int, is_active: bool) -> None:
        await self._run(
            lambda: self._client.table("user_sessions")
            .update({"is_active": is_active})
            .eq("telegram_user_id", telegram_user_id)
            .execute()
        )

    # -- manual_sessions --

    async def get_active_manual_sessions(self) -> list[dict[str, Any]]:
        res = await self._run(
            lambda: self._client.table("manual_sessions")
            .select("*")
            .eq("is_active", True)
            .order("id", desc=False)
            .execute()
        )
        return res.data or []

    async def update_manual_session_status(
        self,
        row_id: int,
        *,
        telegram_user_id: int | None = None,
        username: str | None = _UNSET,
        is_active: bool | None = None,
        last_error: Any = _UNSET,
    ) -> None:
        update_data: dict[str, Any] = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if telegram_user_id is not None:
            update_data["telegram_user_id"] = telegram_user_id
        if username is not _UNSET:
            update_data["username"] = username
        if is_active is not None:
            update_data["is_active"] = is_active
        if last_error is not _UNSET:
            update_data["last_error"] = last_error

        await self._run(
            lambda: self._client.table("manual_sessions")
            .update(update_data)
            .eq("id", row_id)
            .execute()
        )

    # -- user_settings (unified for user_sessions & manual_sessions) --

    async def get_user_settings(self, telegram_user_id: int) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "telegram_user_id": telegram_user_id,
            "mention_enabled": False,
            "mention_template_id": None,
            "welcome_enabled": False,
            "welcome_template_id": None,
            "offline_enabled": False,
            "offline_mode": "manual",
            "offline_template_id": None,
            "offline_cooldown_seconds": DEFAULT_OFFLINE_COOLDOWN_SECONDS,
        }
        res = await self._run(
            lambda: self._client.table("user_settings")
            .select("*")
            .eq("telegram_user_id", telegram_user_id)
            .limit(1)
            .execute()
        )
        if res.data:
            row = res.data[0]
            merged = dict(defaults)
            for key in defaults:
                if row.get(key) is not None:
                    merged[key] = row[key]
            return merged

        # Graceful fallback for existing accounts before user_settings migration
        legacy = await self.get_user_session(telegram_user_id)
        if legacy:
            defaults["mention_enabled"] = bool(legacy.get("mention_enabled", False))
            defaults["mention_template_id"] = legacy.get("mention_template_id")
        return defaults

    async def upsert_user_settings(
        self, telegram_user_id: int, **fields: Any
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "telegram_user_id": telegram_user_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            **fields,
        }
        res = await self._run(
            lambda: self._client.table("user_settings")
            .upsert(payload, on_conflict="telegram_user_id")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def set_mention_config(
        self,
        telegram_user_id: int,
        enabled: bool,
        template_id: str | None = None,
    ) -> None:
        update_data: dict[str, Any] = {"mention_enabled": enabled}
        if template_id is not None:
            update_data["mention_template_id"] = template_id
        await self.upsert_user_settings(telegram_user_id, **update_data)

    async def set_welcome_config(
        self,
        telegram_user_id: int,
        enabled: bool,
        template_id: str | None = None,
    ) -> None:
        update_data: dict[str, Any] = {"welcome_enabled": enabled}
        if template_id is not None:
            update_data["welcome_template_id"] = template_id
        await self.upsert_user_settings(telegram_user_id, **update_data)

    async def set_offline_config(
        self,
        telegram_user_id: int,
        *,
        enabled: bool | None = None,
        mode: str | None = None,
        template_id: str | None = None,
        cooldown_seconds: int | None = None,
    ) -> None:
        update_data: dict[str, Any] = {}
        if enabled is not None:
            update_data["offline_enabled"] = enabled
        if mode is not None:
            update_data["offline_mode"] = mode
        if template_id is not None:
            update_data["offline_template_id"] = template_id
        if cooldown_seconds is not None:
            update_data["offline_cooldown_seconds"] = int(cooldown_seconds)
        if update_data:
            await self.upsert_user_settings(telegram_user_id, **update_data)

    # -- welcomed_users --

    async def list_welcomed_user_ids(self, telegram_user_id: int) -> set[int]:
        res = await self._run(
            lambda: self._client.table("welcomed_users")
            .select("sender_user_id")
            .eq("telegram_user_id", telegram_user_id)
            .execute()
        )
        return {int(row["sender_user_id"]) for row in (res.data or [])}

    async def mark_user_welcomed(
        self, telegram_user_id: int, sender_user_id: int
    ) -> None:
        payload = {
            "telegram_user_id": telegram_user_id,
            "sender_user_id": sender_user_id,
        }
        await self._run(
            lambda: self._client.table("welcomed_users")
            .upsert(payload, on_conflict="telegram_user_id,sender_user_id")
            .execute()
        )

    async def reset_welcomed_users(
        self, telegram_user_id: int, sender_user_id: int | None = None
    ) -> int:
        def _query() -> Any:
            q = (
                self._client.table("welcomed_users")
                .delete()
                .eq("telegram_user_id", telegram_user_id)
            )
            if sender_user_id is not None:
                q = q.eq("sender_user_id", sender_user_id)
            return q.execute()

        res = await self._run(_query)
        return len(res.data or [])

    # -- templates --

    async def create_template(
        self,
        telegram_user_id: int,
        text: str,
        entities_json: list[dict[str, Any]],
    ) -> dict[str, Any]:
        for _ in range(5):
            tpl_id = f"TPL-{uuid.uuid4().hex[:6].upper()}"
            existing = await self.get_template(telegram_user_id, tpl_id)
            if existing is None:
                row = {
                    "id": tpl_id,
                    "telegram_user_id": telegram_user_id,
                    "text": text,
                    "entities_json": entities_json,
                }
                res = await self._run(
                    lambda: self._client.table("templates").insert(row).execute()
                )
                return res.data[0] if res.data else row
        raise RuntimeError("Failed to generate a unique template ID")

    async def get_template(
        self, telegram_user_id: int, template_id: str
    ) -> dict[str, Any] | None:
        norm_id = template_id.strip().upper()
        res = await self._run(
            lambda: self._client.table("templates")
            .select("*")
            .eq("telegram_user_id", telegram_user_id)
            .eq("id", norm_id)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def list_templates(self, telegram_user_id: int) -> list[dict[str, Any]]:
        res = await self._run(
            lambda: self._client.table("templates")
            .select("*")
            .eq("telegram_user_id", telegram_user_id)
            .order("created_at", desc=True)
            .execute()
        )
        return res.data or []

    async def delete_template(self, telegram_user_id: int, template_id: str) -> bool:
        norm_id = template_id.strip().upper()
        res = await self._run(
            lambda: self._client.table("templates")
            .delete()
            .eq("telegram_user_id", telegram_user_id)
            .eq("id", norm_id)
            .execute()
        )
        return bool(res.data)

    # -- keyword_replies --

    async def upsert_keyword_reply(
        self, telegram_user_id: int, trigger_text: str, template_id: str
    ) -> dict[str, Any]:
        trigger_clean = trigger_text.strip()
        existing_rows = await self.list_keyword_replies(telegram_user_id)
        matched = next(
            (r for r in existing_rows if r["trigger_text"].lower() == trigger_clean.lower()),
            None,
        )
        if matched:
            res = await self._run(
                lambda: self._client.table("keyword_replies")
                .update({"trigger_text": trigger_clean, "template_id": template_id})
                .eq("id", matched["id"])
                .execute()
            )
            return res.data[0] if res.data else matched

        row = {
            "telegram_user_id": telegram_user_id,
            "trigger_text": trigger_clean,
            "template_id": template_id,
        }
        res = await self._run(
            lambda: self._client.table("keyword_replies").insert(row).execute()
        )
        return res.data[0] if res.data else row

    async def list_keyword_replies(self, telegram_user_id: int) -> list[dict[str, Any]]:
        res = await self._run(
            lambda: self._client.table("keyword_replies")
            .select("*")
            .eq("telegram_user_id", telegram_user_id)
            .order("created_at", desc=True)
            .execute()
        )
        return res.data or []

    async def delete_keyword_reply(self, telegram_user_id: int, trigger_text: str) -> bool:
        target = trigger_text.strip().lower()
        rows = await self.list_keyword_replies(telegram_user_id)
        matched_ids = [r["id"] for r in rows if r["trigger_text"].lower() == target]
        if not matched_ids:
            return False
        for row_id in matched_ids:
            await self._run(
                lambda rid=row_id: self._client.table("keyword_replies")
                .delete()
                .eq("id", rid)
                .eq("telegram_user_id", telegram_user_id)
                .execute()
            )
        return True

    # -- scheduled_posts --

    async def create_scheduled_post(
        self,
        telegram_user_id: int,
        template_id: str,
        target_chat_id: int,
        run_at: datetime | None = None,
        interval_minutes: int | None = None,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "telegram_user_id": telegram_user_id,
            "template_id": template_id,
            "target_chat_id": target_chat_id,
            "run_at": run_at.astimezone(timezone.utc).isoformat() if run_at else None,
            "interval_minutes": interval_minutes,
            "is_active": True,
        }
        res = await self._run(
            lambda: self._client.table("scheduled_posts").insert(row).execute()
        )
        return res.data[0] if res.data else row

    async def list_active_scheduled_posts(
        self, telegram_user_id: int | None = None
    ) -> list[dict[str, Any]]:
        def _query() -> Any:
            q = (
                self._client.table("scheduled_posts")
                .select("*")
                .eq("is_active", True)
                .order("id", desc=False)
            )
            if telegram_user_id is not None:
                q = q.eq("telegram_user_id", telegram_user_id)
            return q.execute()

        res = await self._run(_query)
        return res.data or []

    async def deactivate_scheduled_post(
        self, job_id: int, telegram_user_id: int | None = None
    ) -> bool:
        def _query() -> Any:
            q = (
                self._client.table("scheduled_posts")
                .update({"is_active": False})
                .eq("id", job_id)
            )
            if telegram_user_id is not None:
                q = q.eq("telegram_user_id", telegram_user_id)
            return q.execute()

        res = await self._run(_query)
        return bool(res.data)

    async def delete_scheduled_post(self, job_id: int, telegram_user_id: int) -> bool:
        res = await self._run(
            lambda: self._client.table("scheduled_posts")
            .delete()
            .eq("id", job_id)
            .eq("telegram_user_id", telegram_user_id)
            .execute()
        )
        return bool(res.data)

    # -- campaigns --

    async def create_campaign(
        self,
        telegram_user_id: int,
        name: str,
        template_id: str,
        target_mode: str,
        folder_name: str | None,
        keywords: list[str],
        max_groups: int,
        delay_seconds: int,
        repeat_interval_minutes: int,
        target_groups: list[dict[str, Any]],
    ) -> dict[str, Any]:
        for _ in range(5):
            cmp_id = f"CMP-{uuid.uuid4().hex[:6].upper()}"
            existing = await self.get_campaign(cmp_id)
            if existing is None:
                now_iso = datetime.now(timezone.utc).isoformat()
                row: dict[str, Any] = {
                    "id": cmp_id,
                    "telegram_user_id": telegram_user_id,
                    "name": name.strip(),
                    "template_id": template_id.strip().upper(),
                    "target_mode": target_mode,
                    "folder_name": folder_name,
                    "keywords": keywords,
                    "max_groups": max(0, int(max_groups)),
                    "delay_seconds": max(MIN_CAMPAIGN_DELAY_SECONDS, int(delay_seconds)),
                    "repeat_interval_minutes": max(0, int(repeat_interval_minutes)),
                    "target_groups": target_groups,
                    "status": "paused",
                    "total_sent": 0,
                    "total_failed": 0,
                    "updated_at": now_iso,
                }
                res = await self._run(
                    lambda r=row: self._client.table("campaigns").insert(r).execute()
                )
                return res.data[0] if res.data else row
        raise RuntimeError("Failed to generate a unique campaign ID")

    async def get_campaign(
        self, campaign_id: str, telegram_user_id: int | None = None
    ) -> dict[str, Any] | None:
        norm_id = campaign_id.strip().upper()

        def _query() -> Any:
            q = self._client.table("campaigns").select("*").eq("id", norm_id)
            if telegram_user_id is not None:
                q = q.eq("telegram_user_id", telegram_user_id)
            return q.limit(1).execute()

        res = await self._run(_query)
        return res.data[0] if res.data else None

    async def list_campaigns(
        self, telegram_user_id: int | None = None, status_filter: str | None = None
    ) -> list[dict[str, Any]]:
        def _query() -> Any:
            q = (
                self._client.table("campaigns")
                .select("*")
                .order("created_at", desc=True)
            )
            if telegram_user_id is not None:
                q = q.eq("telegram_user_id", telegram_user_id)
            if status_filter is not None:
                q = q.eq("status", status_filter)
            return q.execute()

        res = await self._run(_query)
        return res.data or []

    async def update_campaign(
        self,
        campaign_id: str,
        updates: dict[str, Any],
        telegram_user_id: int | None = None,
    ) -> dict[str, Any] | None:
        norm_id = campaign_id.strip().upper()
        payload = {**updates, "updated_at": datetime.now(timezone.utc).isoformat()}

        def _query() -> Any:
            q = self._client.table("campaigns").update(payload).eq("id", norm_id)
            if telegram_user_id is not None:
                q = q.eq("telegram_user_id", telegram_user_id)
            return q.execute()

        res = await self._run(_query)
        return res.data[0] if res.data else None

    async def delete_campaign(self, campaign_id: str, telegram_user_id: int) -> bool:
        norm_id = campaign_id.strip().upper()
        res = await self._run(
            lambda: self._client.table("campaigns")
            .delete()
            .eq("id", norm_id)
            .eq("telegram_user_id", telegram_user_id)
            .execute()
        )
        return bool(res.data)

    # -- bot_users & multi-user isolation --

    async def upsert_bot_user(
        self,
        owner_user_id: int,
        username: str | None = None,
        first_name: str | None = None,
    ) -> dict[str, Any]:
        existing = await self.get_bot_user(owner_user_id)
        if existing:
            res = await self._run(
                lambda: self._client.table("bot_users")
                .update(
                    {
                        "username": username,
                        "first_name": first_name,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                .eq("owner_user_id", owner_user_id)
                .execute()
            )
            return res.data[0] if res.data else existing

        payload = {
            "owner_user_id": owner_user_id,
            "username": username,
            "first_name": first_name,
            "max_accounts": 1,
        }
        res = await self._run(
            lambda: self._client.table("bot_users").insert(payload).execute()
        )
        return res.data[0] if res.data else payload

    async def get_bot_user(self, owner_user_id: int) -> dict[str, Any] | None:
        res = await self._run(
            lambda: self._client.table("bot_users")
            .select("*")
            .eq("owner_user_id", owner_user_id)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def insert_manual_session_for_owner(
        self,
        owner_user_id: int,
        session_string: str,
        label: str | None,
        telegram_user_id: int,
        username: str | None,
    ) -> dict[str, Any]:
        payload = {
            "owner_user_id": owner_user_id,
            "session_string": session_string.strip(),
            "label": label or "NexaPilot",
            "telegram_user_id": telegram_user_id,
            "username": username,
            "is_active": True,
            "last_error": None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        res = await self._run(
            lambda: self._client.table("manual_sessions").insert(payload).execute()
        )
        return res.data[0] if res.data else payload

    async def get_owner_accounts(self, owner_user_id: int) -> list[dict[str, Any]]:
        """Return all active userbot accounts strictly owned by owner_user_id."""
        res_otp = await self._run(
            lambda: self._client.table("user_sessions")
            .select("telegram_user_id,phone_number,username,is_active,created_at")
            .eq("owner_user_id", owner_user_id)
            .eq("is_active", True)
            .execute()
        )
        res_manual = await self._run(
            lambda: self._client.table("manual_sessions")
            .select("id,telegram_user_id,username,label,is_active,created_at")
            .eq("owner_user_id", owner_user_id)
            .eq("is_active", True)
            .execute()
        )

        accounts: list[dict[str, Any]] = []
        seen: set[int] = set()
        for row in res_otp.data or []:
            uid = row.get("telegram_user_id")
            if uid is not None and int(uid) not in seen:
                seen.add(int(uid))
                accounts.append({**row, "source": "user_sessions"})
        for row in res_manual.data or []:
            uid = row.get("telegram_user_id")
            if uid is not None and int(uid) not in seen:
                seen.add(int(uid))
                accounts.append({**row, "source": "manual_sessions"})
        return accounts

    async def deactivate_owner_account(
        self, owner_user_id: int, telegram_user_id: int
    ) -> bool:
        """Strictly deactivate an account owned by owner_user_id."""
        r1 = await self._run(
            lambda: self._client.table("user_sessions")
            .update({"is_active": False})
            .eq("owner_user_id", owner_user_id)
            .eq("telegram_user_id", telegram_user_id)
            .execute()
        )
        r2 = await self._run(
            lambda: self._client.table("manual_sessions")
            .update({"is_active": False})
            .eq("owner_user_id", owner_user_id)
            .eq("telegram_user_id", telegram_user_id)
            .execute()
        )
        return bool(r1.data or r2.data)

    async def mark_session_revoked(
        self,
        telegram_user_id: int,
        reason: str = "Session logged out or revoked",
        *,
        manual_session_id: int | None = None,
    ) -> int | None:
        """
        Mark a dead/revoked Telegram session inactive in Supabase (user_sessions & manual_sessions),
        pause any running campaigns for that account, and return the resolved owner_user_id (if any).
        Safely tolerates optional columns (such as `status`) not existing in the schema.
        """
        owner_id: int | None = None
        short_reason = (reason or "Session logged out or revoked")[:300]

        # 1. Resolve owner_user_id before deactivating (check user_sessions then manual_sessions)
        try:
            r_own1 = await self._run(
                lambda: self._client.table("user_sessions")
                .select("owner_user_id")
                .eq("telegram_user_id", telegram_user_id)
                .limit(1)
                .execute()
            )
            if r_own1.data and r_own1.data[0].get("owner_user_id") is not None:
                owner_id = int(r_own1.data[0]["owner_user_id"])
        except Exception as exc:
            logger.debug("mark_session_revoked owner lookup (user_sessions) skipped: %s", exc)

        if owner_id is None:
            try:
                def _query_manual_owner():
                    q = self._client.table("manual_sessions").select("owner_user_id")
                    if manual_session_id is not None:
                        q = q.eq("id", manual_session_id)
                    else:
                        q = q.eq("telegram_user_id", telegram_user_id)
                    return q.limit(1).execute()

                r_own2 = await self._run(_query_manual_owner)
                if r_own2.data and r_own2.data[0].get("owner_user_id") is not None:
                    owner_id = int(r_own2.data[0]["owner_user_id"])
            except Exception as exc:
                logger.debug("mark_session_revoked owner lookup (manual_sessions) skipped: %s", exc)

        # 2. Deactivate user_sessions row (try with optional `status`, fallback to `is_active` only)
        if telegram_user_id:
            try:
                await self._run(
                    lambda: self._client.table("user_sessions")
                    .update({"is_active": False, "status": "logged_out"})
                    .eq("telegram_user_id", telegram_user_id)
                    .execute()
                )
            except Exception:
                try:
                    await self._run(
                        lambda: self._client.table("user_sessions")
                        .update({"is_active": False})
                        .eq("telegram_user_id", telegram_user_id)
                        .execute()
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to mark user_sessions inactive for user=%s: %s",
                        telegram_user_id,
                        exc,
                    )

        # 3. Deactivate manual_sessions row(s)
        try:
            now_iso = datetime.now(timezone.utc).isoformat()
            if manual_session_id is not None:
                await self._run(
                    lambda: self._client.table("manual_sessions")
                    .update(
                        {
                            "is_active": False,
                            "last_error": short_reason,
                            "updated_at": now_iso,
                        }
                    )
                    .eq("id", manual_session_id)
                    .execute()
                )
            elif telegram_user_id:
                await self._run(
                    lambda: self._client.table("manual_sessions")
                    .update(
                        {
                            "is_active": False,
                            "last_error": short_reason,
                            "updated_at": now_iso,
                        }
                    )
                    .eq("telegram_user_id", telegram_user_id)
                    .execute()
                )
        except Exception as exc:
            logger.debug("manual_sessions deactivation skipped for user=%s: %s", telegram_user_id, exc)

        # 4. Pause any running campaigns strictly belonging to this telegram_user_id
        if telegram_user_id:
            try:
                await self._run(
                    lambda: self._client.table("campaigns")
                    .update({"status": "paused"})
                    .eq("telegram_user_id", telegram_user_id)
                    .eq("status", "running")
                    .execute()
                )
            except Exception as exc:
                logger.debug("Campaign pause on revoke skipped for user=%s: %s", telegram_user_id, exc)

        return owner_id

    # -- monetization, referrals & payment_requests --

    async def update_bot_user(
        self, owner_user_id: int, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        payload = {**updates, "updated_at": datetime.now(timezone.utc).isoformat()}
        res = await self._run(
            lambda: self._client.table("bot_users")
            .update(payload)
            .eq("owner_user_id", owner_user_id)
            .execute()
        )
        return res.data[0] if res.data else await self.get_bot_user(owner_user_id)

    async def get_account_owner_id(self, telegram_user_id: int) -> int | None:
        """Resolve which bot owner_user_id owns a connected userbot telegram_user_id."""
        r1 = await self._run(
            lambda: self._client.table("user_sessions")
            .select("owner_user_id")
            .eq("telegram_user_id", telegram_user_id)
            .eq("is_active", True)
            .limit(1)
            .execute()
        )
        if r1.data and r1.data[0].get("owner_user_id") is not None:
            return int(r1.data[0]["owner_user_id"])

        r2 = await self._run(
            lambda: self._client.table("manual_sessions")
            .select("owner_user_id")
            .eq("telegram_user_id", telegram_user_id)
            .eq("is_active", True)
            .limit(1)
            .execute()
        )
        if r2.data and r2.data[0].get("owner_user_id") is not None:
            return int(r2.data[0]["owner_user_id"])
        return None

    async def record_pending_referral(
        self, referrer_id: int, referred_user_id: int
    ) -> bool:
        """Record a pending referral if not self-referral and user has not been referred yet."""
        if referrer_id == referred_user_id:
            return False
        referrer = await self.get_bot_user(referrer_id)
        if not referrer:
            return False
        try:
            existing = await self._run(
                lambda: self._client.table("referrals")
                .select("id")
                .eq("referred_user_id", referred_user_id)
                .limit(1)
                .execute()
            )
            if existing.data:
                return False
            await self._run(
                lambda: self._client.table("referrals")
                .insert(
                    {
                        "referrer_id": referrer_id,
                        "referred_user_id": referred_user_id,
                        "status": "pending",
                    }
                )
                .execute()
            )
            await self.update_bot_user(referred_user_id, {"referred_by": referrer_id})
            return True
        except Exception as exc:
            logger.debug("record_pending_referral skipped: %s", exc)
            return False

    async def verify_referral_and_increment(self, referred_user_id: int) -> int | None:
        """
        Mark a pending referral as 'verified' (idempotent) and increment referrer's referral_count.
        Returns referrer_id if newly verified, else None.
        """
        res = await self._run(
            lambda: self._client.table("referrals")
            .select("id,referrer_id,status")
            .eq("referred_user_id", referred_user_id)
            .eq("status", "pending")
            .limit(1)
            .execute()
        )
        if not res.data:
            return None
        row = res.data[0]
        ref_id = int(row["referrer_id"])
        upd = await self._run(
            lambda: self._client.table("referrals")
            .update({"status": "verified"})
            .eq("id", row["id"])
            .eq("status", "pending")
            .execute()
        )
        if not upd.data:
            return None

        ref_user = await self.get_bot_user(ref_id)
        new_count = int((ref_user or {}).get("referral_count") or 0) + 1
        await self.update_bot_user(ref_id, {"referral_count": new_count})
        return ref_id

    async def create_payment_request(
        self,
        user_id: int,
        plan_type: str,
        duration_days: int,
        payment_method: str,
        amount_display: str,
        trx_id: str,
        proof_file_id: str | None = None,
    ) -> dict[str, Any]:
        for _ in range(5):
            pay_id = f"PAY-{uuid.uuid4().hex[:6].upper()}"
            existing = await self.get_payment_request(pay_id)
            if existing is None:
                row: dict[str, Any] = {
                    "id": pay_id,
                    "user_id": user_id,
                    "plan_type": plan_type,
                    "duration_days": int(duration_days),
                    "payment_method": payment_method,
                    "amount_display": amount_display,
                    "trx_id": trx_id.strip(),
                    "proof_file_id": proof_file_id,
                    "status": "pending",
                }
                res = await self._run(
                    lambda r=row: self._client.table("payment_requests").insert(r).execute()
                )
                return res.data[0] if res.data else row
        raise RuntimeError("Failed to generate unique payment request ID")

    async def get_payment_request(self, pay_id: str) -> dict[str, Any] | None:
        norm_id = pay_id.strip().upper()
        res = await self._run(
            lambda: self._client.table("payment_requests")
            .select("*")
            .eq("id", norm_id)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def update_payment_request(
        self, pay_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        norm_id = pay_id.strip().upper()
        res = await self._run(
            lambda: self._client.table("payment_requests")
            .update(updates)
            .eq("id", norm_id)
            .execute()
        )
        return res.data[0] if res.data else None

    async def list_user_payment_requests(
        self, user_id: int, limit: int = 20
    ) -> list[dict[str, Any]]:
        res = await self._run(
            lambda: self._client.table("payment_requests")
            .select("*")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return res.data or []

    # -- Autonomous AI Agent tables (agent_configs, agent_action_logs, agent_scheduled_tasks) --

    async def get_agent_config(self, owner_user_id: int) -> dict[str, Any] | None:
        try:
            res = await self._run(
                lambda: self._client.table("agent_configs")
                .select("*")
                .eq("owner_user_id", owner_user_id)
                .limit(1)
                .execute()
            )
            return res.data[0] if res.data else None
        except Exception as exc:
            logger.debug("get_agent_config skipped (ensure migrations/ai_agent.sql was run): %s", exc)
            return None

    async def upsert_agent_config(
        self, owner_user_id: int, config_data: dict[str, Any]
    ) -> dict[str, Any]:
        payload = {
            **config_data,
            "owner_user_id": int(owner_user_id),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        res = await self._run(
            lambda: self._client.table("agent_configs")
            .upsert(payload, on_conflict="owner_user_id")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def create_agent_action_log(
        self,
        *,
        owner_user_id: int,
        trigger_source: str,
        tool_name: str,
        arguments_summary: str,
        status: str,
        result_summary: str,
    ) -> dict[str, Any] | None:
        payload = {
            "owner_user_id": int(owner_user_id),
            "trigger_source": trigger_source,
            "tool_name": tool_name,
            "arguments_summary": arguments_summary[:300],
            "status": status,
            "result_summary": result_summary[:400],
        }
        try:
            res = await self._run(
                lambda: self._client.table("agent_action_logs").insert(payload).execute()
            )
            return res.data[0] if res.data else payload
        except Exception as exc:
            logger.debug("create_agent_action_log skipped: %s", exc)
            return None

    async def list_agent_action_logs(
        self, owner_user_id: int, limit: int = 15
    ) -> list[dict[str, Any]]:
        try:
            res = await self._run(
                lambda: self._client.table("agent_action_logs")
                .select("*")
                .eq("owner_user_id", owner_user_id)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            return res.data or []
        except Exception as exc:
            logger.debug("list_agent_action_logs skipped: %s", exc)
            return []

    async def create_agent_scheduled_task(
        self,
        *,
        owner_user_id: int,
        telegram_user_id: int,
        target_chat: str,
        message_text: str,
        run_at: datetime,
    ) -> dict[str, Any]:
        payload = {
            "owner_user_id": int(owner_user_id),
            "telegram_user_id": int(telegram_user_id),
            "target_chat": str(target_chat),
            "message_text": message_text,
            "run_at": run_at.astimezone(timezone.utc).isoformat(),
            "status": "pending",
        }
        res = await self._run(
            lambda: self._client.table("agent_scheduled_tasks").insert(payload).execute()
        )
        return res.data[0] if res.data else payload

    async def list_pending_agent_scheduled_tasks(self) -> list[dict[str, Any]]:
        try:
            res = await self._run(
                lambda: self._client.table("agent_scheduled_tasks")
                .select("*")
                .eq("status", "pending")
                .execute()
            )
            return res.data or []
        except Exception as exc:
            logger.debug("list_pending_agent_scheduled_tasks skipped: %s", exc)
            return []

    async def update_agent_scheduled_task(
        self, task_id: int, updates: dict[str, Any]
    ) -> None:
        try:
            await self._run(
                lambda: self._client.table("agent_scheduled_tasks")
                .update(updates)
                .eq("id", int(task_id))
                .execute()
            )
        except Exception as exc:
            logger.debug("update_agent_scheduled_task skipped: %s", exc)

    # -- Universal Agent Scheduled Jobs (`agent_jobs`) --

    async def create_agent_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        row = {
            **payload,
            "created_at": payload.get("created_at") or now_iso,
            "updated_at": now_iso,
        }
        res = await self._run(
            lambda: self._client.table("agent_jobs").insert(row).execute()
        )
        return res.data[0] if res.data else row

    async def get_agent_job(
        self, job_id: str, owner_user_id: int | None = None
    ) -> dict[str, Any] | None:
        try:
            def _q():
                q = self._client.table("agent_jobs").select("*").eq("id", str(job_id))
                if owner_user_id is not None:
                    q = q.eq("owner_user_id", int(owner_user_id))
                return q.limit(1).execute()

            res = await self._run(_q)
            return res.data[0] if res.data else None
        except Exception as exc:
            logger.debug("get_agent_job skipped (ensure migrations/agent_jobs.sql was run): %s", exc)
            return None

    async def list_agent_jobs(
        self, owner_user_id: int, status: str | None = None
    ) -> list[dict[str, Any]]:
        try:
            def _q():
                q = (
                    self._client.table("agent_jobs")
                    .select("*")
                    .eq("owner_user_id", int(owner_user_id))
                )
                if status and status != "all":
                    q = q.eq("status", str(status))
                return q.order("created_at", desc=True).execute()

            res = await self._run(_q)
            return res.data or []
        except Exception as exc:
            logger.debug("list_agent_jobs skipped (ensure migrations/agent_jobs.sql was run): %s", exc)
            return []

    async def list_all_active_agent_jobs(self) -> list[dict[str, Any]]:
        try:
            res = await self._run(
                lambda: self._client.table("agent_jobs")
                .select("*")
                .eq("status", "active")
                .execute()
            )
            return res.data or []
        except Exception as exc:
            logger.debug("list_all_active_agent_jobs skipped (ensure migrations/agent_jobs.sql was run): %s", exc)
            return []

    async def update_agent_job(
        self,
        job_id: str,
        updates: dict[str, Any],
        owner_user_id: int | None = None,
    ) -> dict[str, Any] | None:
        payload = {
            **updates,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            def _q():
                q = self._client.table("agent_jobs").update(payload).eq("id", str(job_id))
                if owner_user_id is not None:
                    q = q.eq("owner_user_id", int(owner_user_id))
                return q.execute()

            res = await self._run(_q)
            return res.data[0] if res.data else None
        except Exception as exc:
            logger.debug("update_agent_job skipped: %s", exc)
            return None

    async def delete_agent_job(self, job_id: str, owner_user_id: int) -> bool:
        try:
            res = await self._run(
                lambda: self._client.table("agent_jobs")
                .delete()
                .eq("id", str(job_id))
                .eq("owner_user_id", int(owner_user_id))
                .execute()
            )
            return bool(res.data)
        except Exception as exc:
            logger.debug("delete_agent_job skipped: %s", exc)
            return False

    async def pause_all_user_agent_jobs(
        self,
        owner_user_id: int,
        *,
        status: str = "paused",
        last_status: str = "paused_session",
        last_error: str | None = None,
    ) -> int:
        payload: dict[str, Any] = {
            "status": status,
            "last_status": last_status,
            "next_run_at": None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if last_error is not None:
            payload["last_error"] = last_error[:300]
        try:
            res = await self._run(
                lambda: self._client.table("agent_jobs")
                .update(payload)
                .eq("owner_user_id", int(owner_user_id))
                .eq("status", "active")
                .execute()
            )
            return len(res.data or [])
        except Exception as exc:
            logger.debug("pause_all_user_agent_jobs skipped: %s", exc)
            return 0

    # -- Admin Panel tables (admin_users, app_settings, admin_audit_logs) --

    async def list_admin_users(self) -> list[dict[str, Any]]:
        try:
            res = await self._run(
                lambda: self._client.table("admin_users").select("*").order("created_at").execute()
            )
            return res.data or []
        except Exception as exc:
            logger.debug("list_admin_users skipped (ensure migrations/admin_panel.sql was run): %s", exc)
            return []

    async def upsert_admin_user(
        self,
        telegram_user_id: int,
        *,
        role: str = "admin",
        note: str | None = None,
        added_by: int | None = None,
    ) -> dict[str, Any]:
        payload = {
            "telegram_user_id": int(telegram_user_id),
            "role": role,
            "note": (note or "")[:200] or None,
            "added_by": int(added_by) if added_by is not None else None,
        }
        res = await self._run(
            lambda: self._client.table("admin_users")
            .upsert(payload, on_conflict="telegram_user_id")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def delete_admin_user(self, telegram_user_id: int) -> bool:
        res = await self._run(
            lambda: self._client.table("admin_users")
            .delete()
            .eq("telegram_user_id", int(telegram_user_id))
            .execute()
        )
        return bool(res.data)

    async def list_app_settings(self) -> list[dict[str, Any]]:
        try:
            res = await self._run(
                lambda: self._client.table("app_settings").select("*").execute()
            )
            return res.data or []
        except Exception as exc:
            logger.debug("list_app_settings skipped (ensure migrations/admin_panel.sql was run): %s", exc)
            return []

    async def upsert_app_setting(
        self, key: str, value: Any, *, updated_by: int | None = None
    ) -> dict[str, Any]:
        payload = {
            "key": key,
            "value": value,
            "updated_by": int(updated_by) if updated_by is not None else None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        res = await self._run(
            lambda: self._client.table("app_settings")
            .upsert(payload, on_conflict="key")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def create_admin_audit_log(
        self,
        *,
        admin_user_id: int,
        action: str,
        target_user_id: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        try:
            payload = {
                "admin_user_id": int(admin_user_id),
                "action": action,
                "target_user_id": int(target_user_id) if target_user_id is not None else None,
                "details": details or {},
            }
            await self._run(
                lambda: self._client.table("admin_audit_logs").insert(payload).execute()
            )
        except Exception as exc:
            logger.debug("create_admin_audit_log skipped: %s", exc)

    async def list_all_bot_users(self, limit: int = 500) -> list[dict[str, Any]]:
        try:
            res = await self._run(
                lambda: self._client.table("bot_users")
                .select("*")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            return res.data or []
        except Exception as exc:
            logger.debug("list_all_bot_users failed: %s", exc)
            return []

    async def list_payment_requests_by_status(
        self, status_filter: str = "pending", limit: int = 50
    ) -> list[dict[str, Any]]:
        try:
            def _q():
                q = (
                    self._client.table("payment_requests")
                    .select("*")
                    .order("created_at", desc=True)
                    .limit(limit)
                )
                if status_filter and status_filter != "all":
                    q = q.eq("status", status_filter)
                return q.execute()

            res = await self._run(_q)
            return res.data or []
        except Exception as exc:
            logger.debug("list_payment_requests_by_status failed: %s", exc)
            return []


# ---------------------------------------------------------------------------
# Pyrogram / Kurigram In-Memory Userbot Manager
# ---------------------------------------------------------------------------


class UserbotManager:
    """Manages all in-memory Pyrogram/Kurigram userbot clients, handlers, and schedules."""

    def __init__(
        self,
        db: SupabaseStore,
        scheduler: AsyncIOScheduler,
        api_id: int,
        api_hash: str,
        tz: ZoneInfo,
        cache: Any = None,
    ) -> None:
        self.db = db
        self.scheduler = scheduler
        self.api_id = api_id
        self.api_hash = api_hash
        self.tz = tz
        self.cache = cache

        # Active userbot registry: telegram_user_id -> Client
        self.active_clients: dict[int, Client] = {}
        # Source & account metadata: telegram_user_id -> {source, label, username, manual_session_id}
        self.session_metadata: dict[int, dict[str, Any]] = {}
        # Owner resolution cache: telegram_user_id -> owner_user_id (or None if legacy unowned)
        self._owner_id_cache: dict[int, int | None] = {}

        # Per-user in-memory caches for low-latency message handling
        self._mention_cache: dict[int, tuple[bool, str | None]] = {}
        self._welcome_cache: dict[int, tuple[bool, str | None]] = {}
        self._welcomed_users_cache: dict[int, set[int]] = {}
        # (enabled, mode, template_id, cooldown_seconds)
        self._offline_cache: dict[int, tuple[bool, str, str | None, int]] = {}
        self._keyword_cache: dict[int, list[dict[str, Any]]] = {}
        self._template_cache: dict[int, dict[str, dict[str, Any]]] = {}

        # Anti-spam / loop prevention cooldowns & online status cache
        self._mention_cooldowns: dict[tuple[int, int], float] = {}
        self._keyword_cooldowns: dict[tuple[int, int, str], float] = {}
        self._offline_cooldowns: dict[tuple[int, int], float] = {}
        self._online_status_cache: dict[int, tuple[bool, float]] = {}
        self._replied_messages: deque[tuple[int, int, int]] = deque(maxlen=500)

        # Campaign runtime: campaign_id -> (telegram_user_id, asyncio.Task)
        self._campaign_tasks: dict[str, tuple[int, asyncio.Task[Any]]] = {}
        # Interactive campaign creation wizard state: telegram_user_id -> wizard dict
        self._campaign_wizards: dict[int, dict[str, Any]] = {}
        # Per-account send lock so multiple simultaneous campaigns pace safely
        self._account_send_locks: dict[int, asyncio.Lock] = {}

        # Controller bot reference, AI Agent engine & dead-session notification queue / re-entrancy guard
        self._bot_ref: Any = None
        self._agent_engine: Any = None
        self._agent_scheduler: Any = None
        self._pending_revoked_notices: list[tuple[int, int, str]] = []
        self._revoking_users: set[int] = set()

    def set_bot(self, bot: Any) -> None:
        """Attach the ftmgram NexaPilotBot instance for user logout/revocation alerts."""
        self._bot_ref = bot

    def set_agent_engine(self, engine: Any) -> None:
        """Attach the NexaAgentEngine for autonomous incoming message handling."""
        self._agent_engine = engine

    def set_agent_scheduler(self, agent_scheduler: Any) -> None:
        """Attach the UniversalAgentScheduler for lifecycle & logout/ban cleanup."""
        self._agent_scheduler = agent_scheduler

    def register_agent_task_job(self, row: dict[str, Any]) -> None:
        """Schedule a persistent one-time agent_scheduled_tasks row in APScheduler."""
        task_id = row.get("id")
        if task_id is None or self.scheduler is None:
            return
        raw_run = row.get("run_at")
        if not raw_run:
            return
        try:
            run_dt = (
                raw_run
                if isinstance(raw_run, datetime)
                else datetime.fromisoformat(str(raw_run).replace("Z", "+00:00"))
            )
            if run_dt.tzinfo is None:
                run_dt = run_dt.replace(tzinfo=timezone.utc)
        except Exception:
            return
        self.scheduler.add_job(
            self._execute_agent_scheduled_task,
            trigger=DateTrigger(run_date=run_dt, timezone=timezone.utc),
            args=[
                int(task_id),
                int(row["owner_user_id"]),
                int(row.get("telegram_user_id") or 0),
                str(row["target_chat"]),
                str(row["message_text"]),
            ],
            id=f"agent_task_{task_id}",
            replace_existing=True,
            misfire_grace_time=300,
        )

    async def reload_agent_scheduled_tasks(self) -> None:
        """Reload pending one-time AI Agent scheduled messages into APScheduler on startup."""
        rows = await self.db.list_pending_agent_scheduled_tasks()
        now = datetime.now(timezone.utc)
        loaded = 0
        for row in rows:
            try:
                raw_run = row.get("run_at")
                run_dt = datetime.fromisoformat(str(raw_run).replace("Z", "+00:00"))
                if run_dt.tzinfo is None:
                    run_dt = run_dt.replace(tzinfo=timezone.utc)
                if run_dt <= now:
                    await self.db.update_agent_scheduled_task(
                        int(row["id"]), {"status": "failed", "last_error": "Missed run window"}
                    )
                    continue
                self.register_agent_task_job(row)
                loaded += 1
            except Exception as exc:
                logger.debug("Skipping invalid agent_scheduled_tasks row %s: %s", row.get("id"), exc)
        if loaded:
            logger.info("Reloaded %d pending AI Agent scheduled task(s).", loaded)

    async def _execute_agent_scheduled_task(
        self,
        task_id: int,
        owner_user_id: int,
        telegram_user_id: int,
        target_chat: str,
        message_text: str,
    ) -> None:
        from entitlements import is_user_plan_active

        if not await is_user_plan_active(self.db, self.cache, owner_user_id):
            await self.db.update_agent_scheduled_task(
                task_id, {"status": "cancelled", "last_error": "Plan expired"}
            )
            return

        uid = telegram_user_id
        if not uid:
            accounts = await self.db.get_owner_accounts(owner_user_id)
            if accounts:
                uid = int(accounts[0]["telegram_user_id"])
        client = self.active_clients.get(uid)
        if client is None:
            await self.db.update_agent_scheduled_task(
                task_id, {"status": "failed", "last_error": "Userbot offline"}
            )
            return

        target: int | str = int(target_chat) if str(target_chat).lstrip("-").isdigit() else target_chat
        try:
            await client.send_message(chat_id=target, text=message_text, parse_mode=ParseMode.DISABLED)
            await self.db.update_agent_scheduled_task(task_id, {"status": "sent", "last_error": None})
            logger.info("Executed agent scheduled task #%s -> %s (owner=%s)", task_id, target, owner_user_id)
        except DEAD_SESSION_ERRORS as exc:
            await self.db.update_agent_scheduled_task(
                task_id, {"status": "failed", "last_error": f"Session revoked: {type(exc).__name__}"}
            )
            await self.handle_session_revoked(
                uid,
                f"Agent scheduled task #{task_id}: {type(exc).__name__}",
                owner_user_id=owner_user_id,
            )
        except Exception as exc:
            await self.db.update_agent_scheduled_task(
                task_id, {"status": "failed", "last_error": str(exc)[:240]}
            )

    async def _notify_user_session_revoked(
        self, owner_user_id: int, telegram_user_id: int, reason: str
    ) -> None:
        """Send a clean ftmgram alert with Premium Custom Emojis and Reconnect button (never raises)."""
        bot = self._bot_ref
        if bot is None or not getattr(bot, "is_running", False):
            # Queue until ftmgram bot finishes starting
            if not any(o == owner_user_id and u == telegram_user_id for o, u, _ in self._pending_revoked_notices):
                self._pending_revoked_notices.append((owner_user_id, telegram_user_id, reason))
            return

        try:
            from ftmgram.types import InlineKeyboardMarkup, WebAppInfo
            from config import get_mini_app_url
            from emojis import RichText, make_button

            r = RichText()
            r.line("Connected Account Logged Out / Revoked", icon="disconnected")
            r.line("==================================")
            r.line(
                f"Your connected Telegram account (ID: {telegram_user_id}) was logged out or revoked by Telegram.",
                icon="warn",
            )
            r.line("Your active campaigns and scheduled posts were paused safely.")
            r.line("Your account slot is now free — reconnect anytime below.", icon="ok")

            rows: list[list[Any]] = [
                [make_button("Reconnect Account", "np:acc:connect", "connect_otp", style="success")]
            ]
            mini_url = get_mini_app_url()
            if mini_url:
                rows.append(
                    [
                        make_button(
                            "Open NexaPilot App",
                            emoji_key="webapp",
                            style="primary",
                            web_app=WebAppInfo(url=mini_url),
                        )
                    ]
                )
            rows.append([make_button("Main Menu", "np:home", "home", style="primary")])
            kb = InlineKeyboardMarkup(rows)

            await bot.send_ui(owner_user_id, r, kb)
            logger.info(
                "Sent session-revoked notification to owner=%s for dead user_id=%s",
                owner_user_id,
                telegram_user_id,
            )
        except Exception as exc:
            logger.warning(
                "Could not send session-revoked notification to owner=%s (bot blocked or unreachable): %s",
                owner_user_id,
                exc,
            )

    async def flush_pending_revoked_notifications(self) -> None:
        """Deliver any dead-session alerts queued before ftmgram finished starting."""
        if not self._pending_revoked_notices:
            return
        if self._bot_ref is None or not getattr(self._bot_ref, "is_running", False):
            return
        pending = list(self._pending_revoked_notices)
        self._pending_revoked_notices.clear()
        for owner_id, tg_uid, reason in pending:
            await self._notify_user_session_revoked(owner_id, tg_uid, reason)

    async def handle_session_revoked(
        self,
        user_id: int,
        reason: str = "Session logged out or revoked",
        *,
        owner_user_id: int | None = None,
        manual_session_id: int | None = None,
    ) -> None:
        """
        Centralized crash-proof handler for any dead/logged-out/revoked Telegram session:
        1. Marks user_sessions / manual_sessions inactive & pauses running campaigns in Supabase.
        2. Cancels only this user's campaign tasks, removes only this user's APScheduler jobs,
           and safely cleans up the dead client from memory.
        3. Invalidates Redis cache so Bot Dashboard & Mini App immediately show 0/1 slot free.
        4. Sends (or queues) an ftmgram alert to owner_user_id with a Green Reconnect button.
        """
        guard_key = user_id if user_id else -(manual_session_id or 0)
        if guard_key in self._revoking_users:
            return
        self._revoking_users.add(guard_key)
        try:
            logger.warning(
                "[SESSION REVOKED] Handling dead session for user_id=%s (manual_id=%s): %s",
                user_id,
                manual_session_id,
                reason,
            )

            # 1. Resolve owner & update Supabase (is_active=False, pause running campaigns)
            resolved_owner = owner_user_id
            if resolved_owner is None and user_id:
                resolved_owner = self._owner_id_cache.get(user_id)
            db_owner = await self.db.mark_session_revoked(
                user_id,
                reason=reason,
                manual_session_id=manual_session_id,
            )
            if resolved_owner is None:
                resolved_owner = db_owner

            # 2. Remove only this user's APScheduler jobs (sched_*) and pause Universal agent_jobs
            if user_id and self.scheduler is not None:
                try:
                    for job in list(self.scheduler.get_jobs()):
                        if job.id.startswith("sched_") and len(job.args) >= 2 and int(job.args[1]) == int(user_id):
                            try:
                                self.scheduler.remove_job(job.id)
                            except Exception:
                                pass
                except Exception as exc:
                    logger.debug("Scheduler cleanup on revoke for user=%s failed: %s", user_id, exc)

            if self._agent_scheduler is not None:
                owner_for_jobs = resolved_owner or (user_id if user_id else None)
                if owner_for_jobs:
                    try:
                        await self._agent_scheduler.pause_user_jobs(
                            int(owner_for_jobs),
                            reason="paused_session",
                            last_error=reason,
                        )
                    except Exception as exc:
                        logger.debug("Agent jobs pause on revoke for %s failed: %s", owner_for_jobs, exc)

            # 3. Cancel this user's campaign tasks & safely clean up dead client in memory
            if user_id:
                try:
                    await self.stop_client(user_id)
                except Exception as exc:
                    logger.debug("stop_client during revoke for user=%s ignored: %s", user_id, exc)
                self._owner_id_cache.pop(user_id, None)

            # 4. Invalidate Redis cache so Bot & Mini App immediately reflect 0/1 account slot
            if self.cache is not None:
                targets = {t for t in (resolved_owner, user_id) if t}
                for tid in targets:
                    try:
                        await self.cache.invalidate_user_cache(int(tid))
                    except Exception as exc:
                        logger.debug("Redis invalidation on revoke for %s failed: %s", tid, exc)

            # 5. Notify the user via ftmgram bot (or queue until bot is online)
            notify_target = resolved_owner or (user_id if user_id else None)
            if notify_target:
                await self._notify_user_session_revoked(int(notify_target), int(user_id), reason)
        except Exception as exc:
            logger.exception("Unexpected error inside handle_session_revoked(user_id=%s): %s", user_id, exc)
        finally:
            self._revoking_users.discard(guard_key)

    async def _check_account_entitlement(
        self, telegram_user_id: int, feature: str | None = None
    ) -> bool:
        """
        Strict backend plan/expiry guard for Kurigram workers (campaigns, schedules, auto-replies).
        Uses Redis-cached entitlement checks (TTL 60s) via entitlements.is_user_plan_active.
        """
        if telegram_user_id not in self._owner_id_cache:
            try:
                self._owner_id_cache[telegram_user_id] = await self.db.get_account_owner_id(
                    telegram_user_id
                )
            except Exception:
                return True
        owner_id = self._owner_id_cache.get(telegram_user_id)
        if owner_id is None:
            return True
        try:
            from entitlements import is_user_plan_active

            return await is_user_plan_active(self.db, self.cache, owner_id, feature=feature)
        except Exception as exc:
            logger.warning("Entitlement check failed for owner=%s: %s", owner_id, exc)
            return True

    # -- Lifecycle --

    def _build_client(self, name: str, session_string: str) -> Client:
        """Create an in-memory Kurigram Client configured for high-traffic resilience."""
        return Client(
            name=name,
            api_id=self.api_id,
            api_hash=self.api_hash,
            session_string=session_string,
            in_memory=True,
            sleep_threshold=CLIENT_SLEEP_THRESHOLD,
            skip_updates=True,
            fetch_stories=False,
            fetch_stickers=False,
            device_model=CLIENT_DEVICE_MODEL,
            system_version=CLIENT_SYSTEM_VERSION,
            app_version=CLIENT_APP_VERSION,
        )

    async def _send_connected_notice(
        self, client: Client, telegram_user_id: int, *, is_new_login: bool = False
    ) -> None:
        try:
            status_line = (
                "Your account is now connected!"
                if is_new_login
                else "Your userbot is online and connected!"
            )
            await client.send_message(
                chat_id="me",
                text=(
                    f"{status_line}\n"
                    f"Use /help here in Saved Messages to see all available commands."
                ),
                parse_mode=ParseMode.DISABLED,
            )
            logger.info(
                "Sent connection confirmation to Saved Messages for user_id=%s",
                telegram_user_id,
            )
        except Exception as exc:
            logger.warning(
                "Could not send connection confirmation to Saved Messages for user_id=%s: %s",
                telegram_user_id,
                exc,
            )

    async def start_all_sessions(self) -> None:
        """Load active sessions from user_sessions first, then manual_sessions, with full per-account isolation."""
        seen_session_strings: set[str] = set()
        started_count = 0

        # 1. Endpoint-authenticated sessions (take precedence)
        try:
            sessions = await self.db.get_active_sessions()
        except Exception as exc:
            logger.exception("Failed to load user_sessions from Supabase: %s", exc)
            sessions = []

        logger.info("Found %d active user_sessions row(s) in Supabase.", len(sessions))
        for row in sessions:
            user_id = 0
            try:
                user_id = int(row["telegram_user_id"])
                session_string = (row.get("session_string") or "").strip()
                if not session_string:
                    continue
                if started_count > 0:
                    await asyncio.sleep(STARTUP_STAGGER_SECONDS)
                await self.start_client(
                    user_id,
                    session_string,
                    source="user_sessions",
                    username=row.get("username"),
                )
                seen_session_strings.add(session_string)
                started_count += 1
            except DEAD_SESSION_ERRORS as exc:
                logger.error(
                    "Session for user %s is dead/revoked at startup (%s); running handle_session_revoked.",
                    user_id,
                    exc,
                )
                raw_owner = row.get("owner_user_id")
                await self.handle_session_revoked(
                    user_id,
                    f"Startup {type(exc).__name__}: {exc}",
                    owner_user_id=int(raw_owner) if raw_owner is not None else None,
                )
                continue
            except Exception as exc:
                logger.exception("Failed to start userbot client for user %s: %s", user_id, exc)
                continue

        # 2. User-pasted manual_sessions rows
        try:
            manual_rows = await self.db.get_active_manual_sessions()
        except Exception as exc:
            logger.warning(
                "Could not load manual_sessions table (ensure SQL migration has been run): %s",
                exc,
            )
            return

        logger.info("Found %d active manual_sessions row(s) in Supabase.", len(manual_rows))
        for row in manual_rows:
            try:
                started = await self.start_manual_client(
                    row,
                    seen_session_strings=seen_session_strings,
                    stagger=(started_count > 0),
                )
                if started:
                    started_count += 1
            except Exception as exc:
                logger.exception(
                    "Unexpected error starting manual_sessions row id=%s: %s",
                    row.get("id"),
                    exc,
                )
                continue

    async def _safe_update_manual_status(self, row_id: int, **kwargs: Any) -> None:
        """Update manual_sessions status without letting a transient DB error abort startup."""
        try:
            await self.db.update_manual_session_status(row_id, **kwargs)
        except Exception as db_exc:
            logger.warning(
                "Failed to update manual_sessions status for id=%s: %s",
                row_id,
                db_exc,
            )

    async def start_manual_client(
        self,
        row: dict[str, Any],
        *,
        seen_session_strings: set[str] | None = None,
        stagger: bool = False,
        notify_connected: bool = True,
    ) -> bool:
        """Start a single client from manual_sessions with dedup, get_me() backfill, and error tracking."""
        row_id = int(row["id"])
        label = row.get("label")
        raw_session = (row.get("session_string") or "").strip()

        if not raw_session:
            logger.warning("manual_sessions id=%s has an empty session_string; marking inactive.", row_id)
            await self._safe_update_manual_status(
                row_id, is_active=False, last_error="Empty session_string"
            )
            return False

        if seen_session_strings is not None and raw_session in seen_session_strings:
            logger.info("manual_sessions id=%s skipped (duplicate session_string already active).", row_id)
            await self._safe_update_manual_status(
                row_id, last_error="Duplicate: session_string already active"
            )
            return False

        known_uid = row.get("telegram_user_id")
        if known_uid is not None and int(known_uid) in self.active_clients:
            logger.info(
                "manual_sessions id=%s skipped (telegram_user_id=%s already active).",
                row_id,
                known_uid,
            )
            await self._safe_update_manual_status(
                row_id, last_error="Duplicate: account already active"
            )
            return False

        if stagger:
            await asyncio.sleep(STARTUP_STAGGER_SECONDS)

        client: Client | None = None
        registered_uid: int | None = None
        try:
            client = self._build_client(f"manual_{row_id}", raw_session)
            await client.start()
            me = await client.get_me()
            telegram_user_id = int(me.id)
            username = getattr(me, "username", None)

            # Post-connect deduplication (handles two distinct strings for the same Telegram account)
            if telegram_user_id in self.active_clients:
                logger.info(
                    "manual_sessions id=%s resolved to user_id=%s which is already active; stopping duplicate.",
                    row_id,
                    telegram_user_id,
                )
                try:
                    await client.stop()
                except Exception:
                    pass
                await self._safe_update_manual_status(
                    row_id,
                    telegram_user_id=telegram_user_id,
                    username=username,
                    last_error="Duplicate: account already active",
                )
                return False

            await self.db.update_manual_session_status(
                row_id,
                telegram_user_id=telegram_user_id,
                username=username,
                is_active=True,
                last_error=None,
            )
            await self.refresh_user_cache(telegram_user_id)

            self._attach_handlers(client, telegram_user_id)
            self.active_clients[telegram_user_id] = client
            self.session_metadata[telegram_user_id] = {
                "source": "manual_sessions",
                "label": label,
                "username": username,
                "manual_session_id": row_id,
            }
            if seen_session_strings is not None:
                seen_session_strings.add(raw_session)
            registered_uid = telegram_user_id

            tpl_count = len(self._template_cache.get(telegram_user_id, {}))
            kw_count = len(self._keyword_cache.get(telegram_user_id, []))
            logger.info(
                "Started manual_sessions client id=%s for user_id=%s (@%s, label=%s, templates=%d, keywords=%d)",
                row_id,
                telegram_user_id,
                username,
                label,
                tpl_count,
                kw_count,
            )

            if notify_connected:
                await self._send_connected_notice(client, telegram_user_id, is_new_login=False)

            return True

        except (
            *DEAD_SESSION_ERRORS,
            ValueError,
            TypeError,
            binascii.Error,
            struct.error,
        ) as exc:
            if registered_uid is not None:
                if self.active_clients.get(registered_uid) is client:
                    self.active_clients.pop(registered_uid, None)
                    self.session_metadata.pop(registered_uid, None)
                if seen_session_strings is not None:
                    seen_session_strings.discard(raw_session)
            if client is not None:
                try:
                    if getattr(client, "is_connected", False):
                        await client.stop()
                except Exception:
                    pass
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.error(
                "manual_sessions id=%s is invalid/revoked/corrupt (%s); marking inactive.",
                row_id,
                err_msg,
            )
            raw_owner = row.get("owner_user_id")
            target_uid = int(registered_uid or known_uid or 0)
            if isinstance(exc, DEAD_SESSION_ERRORS) and (target_uid or raw_owner is not None):
                await self.handle_session_revoked(
                    target_uid,
                    f"Startup {err_msg}",
                    owner_user_id=int(raw_owner) if raw_owner is not None else None,
                    manual_session_id=row_id,
                )
            else:
                await self._safe_update_manual_status(
                    row_id, is_active=False, last_error=err_msg
                )
            return False

        except Exception as exc:
            if registered_uid is not None:
                if self.active_clients.get(registered_uid) is client:
                    self.active_clients.pop(registered_uid, None)
                    self.session_metadata.pop(registered_uid, None)
                if seen_session_strings is not None:
                    seen_session_strings.discard(raw_session)
            if client is not None:
                try:
                    if getattr(client, "is_connected", False):
                        await client.stop()
                except Exception:
                    pass
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.exception(
                "Transient error starting manual_sessions id=%s (keeping active): %s",
                row_id,
                err_msg,
            )
            await self._safe_update_manual_status(
                row_id, is_active=True, last_error=err_msg
            )
            return False

    async def start_client(
        self,
        telegram_user_id: int,
        session_string: str,
        notify_connected: bool = True,
        is_new_login: bool = False,
        source: str = "user_sessions",
        label: str | None = None,
        manual_session_id: int | None = None,
        username: str | None = None,
    ) -> Client:
        """Start (or restart) an in-memory Kurigram client with all automation handlers."""
        if telegram_user_id in self.active_clients:
            logger.debug("Stopping existing client for user_id=%s before restart", telegram_user_id)
            await self.stop_client(telegram_user_id)

        client = self._build_client(f"userbot_{telegram_user_id}", session_string.strip())

        self._attach_handlers(client, telegram_user_id)
        await client.start()

        resolved_username = username
        if resolved_username is None:
            resolved_username = getattr(getattr(client, "me", None), "username", None)

        self.active_clients[telegram_user_id] = client
        self.session_metadata[telegram_user_id] = {
            "source": source,
            "label": label,
            "username": resolved_username,
            "manual_session_id": manual_session_id,
        }
        await self.refresh_user_cache(telegram_user_id)

        tpl_count = len(self._template_cache.get(telegram_user_id, {}))
        kw_count = len(self._keyword_cache.get(telegram_user_id, []))
        mention_enabled, mention_tpl = self._mention_cache.get(telegram_user_id, (False, None))
        welcome_enabled, welcome_tpl = self._welcome_cache.get(telegram_user_id, (False, None))
        offline_enabled, offline_mode, offline_tpl, _ = self._offline_cache.get(
            telegram_user_id, (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS)
        )
        logger.info(
            "Started in-memory userbot client for user_id=%s (source=%s, templates=%d, keywords=%d, mention=%s/%s, welcome=%s/%s, offline=%s[%s]/%s)",
            telegram_user_id,
            source,
            tpl_count,
            kw_count,
            mention_enabled,
            mention_tpl,
            welcome_enabled,
            welcome_tpl,
            offline_enabled,
            offline_mode,
            offline_tpl,
        )

        if notify_connected:
            await self._send_connected_notice(client, telegram_user_id, is_new_login=is_new_login)

        return client

    async def stop_client(self, telegram_user_id: int) -> None:
        # Cancel any running campaign tasks for this user (keep DB status for auto-resume)
        for cmp_id, (owner_id, task) in list(self._campaign_tasks.items()):
            if owner_id == telegram_user_id:
                self._campaign_tasks.pop(cmp_id, None)
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

        self._campaign_wizards.pop(telegram_user_id, None)
        self._account_send_locks.pop(telegram_user_id, None)

        client = self.active_clients.pop(telegram_user_id, None)
        self.session_metadata.pop(telegram_user_id, None)
        self._online_status_cache.pop(telegram_user_id, None)
        self._welcomed_users_cache.pop(telegram_user_id, None)
        self._mention_cache.pop(telegram_user_id, None)
        self._welcome_cache.pop(telegram_user_id, None)
        self._offline_cache.pop(telegram_user_id, None)
        self._keyword_cache.pop(telegram_user_id, None)
        self._template_cache.pop(telegram_user_id, None)
        for cooldown_map in (
            self._mention_cooldowns,
            self._keyword_cooldowns,
            self._offline_cooldowns,
        ):
            for cd_key in [k for k in cooldown_map if k[0] == telegram_user_id]:
                cooldown_map.pop(cd_key, None)
        if client is not None:
            try:
                await client.stop()
            except Exception as exc:
                logger.warning("Error stopping client for user_id=%s: %s", telegram_user_id, exc)

    async def logout_and_disconnect_client(self, telegram_user_id: int) -> bool:
        """
        Fully disconnect an account:
        1. Stop running campaigns & mark them stopped in Supabase.
        2. Remove APScheduler jobs & deactivate scheduled_posts in Supabase.
        3. Disable mention, welcome, and offline auto-replies.
        4. Call client.log_out() on the active Kurigram client so Telegram
           terminates the session from Settings -> Devices / Active Sessions.
        5. Clean up in-memory client registry & caches.
        Returns True if Telegram log_out() succeeded cleanly, False otherwise.
        """
        # 1. Cancel & mark running campaigns stopped
        for cmp_id, (owner_id, task) in list(self._campaign_tasks.items()):
            if owner_id == telegram_user_id:
                self._campaign_tasks.pop(cmp_id, None)
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                try:
                    await self.db.update_campaign(cmp_id, {"status": "stopped"}, telegram_user_id)
                except Exception as exc:
                    logger.warning("Failed to mark campaign %s stopped on logout: %s", cmp_id, exc)

        # 2. Remove APScheduler jobs & deactivate scheduled_posts + pause Universal agent_jobs
        try:
            active_jobs = await self.db.list_active_scheduled_posts(telegram_user_id)
            for row in active_jobs:
                job_id = int(row["id"])
                sched_id = f"sched_{job_id}"
                if self.scheduler.get_job(sched_id):
                    self.scheduler.remove_job(sched_id)
                await self.db.deactivate_scheduled_post(job_id, telegram_user_id)
        except Exception as exc:
            logger.warning("Error cleaning up scheduled jobs on logout for user=%s: %s", telegram_user_id, exc)

        if self._agent_scheduler is not None:
            owner_for_jobs = self._owner_id_cache.get(telegram_user_id) or telegram_user_id
            try:
                await self._agent_scheduler.pause_user_jobs(
                    int(owner_for_jobs),
                    reason="paused_logout",
                    last_error="Account logged out by user",
                )
            except Exception as exc:
                logger.warning("Error pausing agent_jobs on logout for user=%s: %s", owner_for_jobs, exc)

        # 3. Disable auto-replies in DB
        try:
            await self.db.set_mention_config(telegram_user_id, enabled=False)
            await self.db.set_welcome_config(telegram_user_id, enabled=False)
            await self.db.set_offline_config(telegram_user_id, enabled=False)
        except Exception as exc:
            logger.warning("Error disabling auto-replies on logout for user=%s: %s", telegram_user_id, exc)

        # 4. Real Telegram device logout via Kurigram client.log_out()
        logged_out_remotely = False
        client = self.active_clients.get(telegram_user_id)
        if client is not None:
            try:
                await client.log_out()
                logged_out_remotely = True
                logger.info("Telegram device log_out() succeeded for user_id=%s", telegram_user_id)
            except Exception as exc:
                logger.warning(
                    "Telegram log_out() failed or session already revoked for user_id=%s: %s",
                    telegram_user_id,
                    exc,
                )

        # 5. Clean up registry & caches (and stop client if still connected)
        await self.stop_client(telegram_user_id)
        return logged_out_remotely

    async def stop_all_clients(self) -> None:
        user_ids = list(self.active_clients.keys())
        for user_id in user_ids:
            await self.stop_client(user_id)
        logger.info("Stopped %d userbot client(s).", len(user_ids))

    async def refresh_user_cache(self, telegram_user_id: int) -> None:
        """Sync mention, welcome, offline settings, welcomed users, keyword rules, and templates."""
        settings = await self.db.get_user_settings(telegram_user_id)
        self._mention_cache[telegram_user_id] = (
            bool(settings.get("mention_enabled", False)),
            settings.get("mention_template_id"),
        )
        self._welcome_cache[telegram_user_id] = (
            bool(settings.get("welcome_enabled", False)),
            settings.get("welcome_template_id"),
        )
        mode = str(settings.get("offline_mode") or "manual").lower()
        if mode not in ("manual", "auto"):
            mode = "manual"
        cooldown_s = int(settings.get("offline_cooldown_seconds") or DEFAULT_OFFLINE_COOLDOWN_SECONDS)
        self._offline_cache[telegram_user_id] = (
            bool(settings.get("offline_enabled", False)),
            mode,
            settings.get("offline_template_id"),
            cooldown_s,
        )

        try:
            self._welcomed_users_cache[telegram_user_id] = await self.db.list_welcomed_user_ids(
                telegram_user_id
            )
        except Exception as exc:
            logger.warning(
                "Could not load welcomed_users for user_id=%s: %s", telegram_user_id, exc
            )
            self._welcomed_users_cache.setdefault(telegram_user_id, set())

        templates = await self.db.list_templates(telegram_user_id)
        self._template_cache[telegram_user_id] = {t["id"]: t for t in templates}

        keywords = await self.db.list_keyword_replies(telegram_user_id)
        # Sort longest trigger first for more specific matching
        keywords.sort(key=lambda r: len(r.get("trigger_text", "")), reverse=True)
        self._keyword_cache[telegram_user_id] = keywords

    async def _get_template_cached(
        self, telegram_user_id: int, template_id: str | None
    ) -> dict[str, Any] | None:
        if not template_id:
            return None
        norm_id = template_id.strip().upper()
        user_tpls = self._template_cache.setdefault(telegram_user_id, {})
        if norm_id in user_tpls:
            return user_tpls[norm_id]
        tpl = await self.db.get_template(telegram_user_id, norm_id)
        if tpl:
            user_tpls[norm_id] = tpl
        return tpl

    # -- Scheduler Management --

    async def reload_scheduled_posts(self) -> None:
        """Reload all active one-time and recurring scheduled posts from Supabase into APScheduler."""
        rows = await self.db.list_active_scheduled_posts()
        now_utc = datetime.now(timezone.utc)
        loaded = 0

        for row in rows:
            job_id = int(row["id"])
            if row.get("interval_minutes"):
                self._register_interval_job(
                    job_id=job_id,
                    telegram_user_id=int(row["telegram_user_id"]),
                    template_id=row["template_id"],
                    target_chat_id=int(row["target_chat_id"]),
                    interval_minutes=int(row["interval_minutes"]),
                )
                loaded += 1
            elif row.get("run_at"):
                run_dt = datetime.fromisoformat(str(row["run_at"]).replace("Z", "+00:00"))
                if run_dt <= now_utc:
                    logger.info(
                        "Deactivating expired one-time schedule job_id=%s (run_at=%s).",
                        job_id,
                        row["run_at"],
                    )
                    await self.db.deactivate_scheduled_post(job_id)
                    continue
                self._register_onetime_job(
                    job_id=job_id,
                    telegram_user_id=int(row["telegram_user_id"]),
                    template_id=row["template_id"],
                    target_chat_id=int(row["target_chat_id"]),
                    run_dt=run_dt.astimezone(self.tz),
                )
                loaded += 1

        logger.info("Reloaded %d active scheduled post(s) into APScheduler.", loaded)

    def _register_onetime_job(
        self,
        job_id: int,
        telegram_user_id: int,
        template_id: str,
        target_chat_id: int,
        run_dt: datetime,
    ) -> None:
        self.scheduler.add_job(
            self._execute_scheduled_post,
            trigger=DateTrigger(run_date=run_dt, timezone=self.tz),
            id=f"sched_{job_id}",
            replace_existing=True,
            kwargs={
                "job_id": job_id,
                "telegram_user_id": telegram_user_id,
                "template_id": template_id,
                "target_chat_id": target_chat_id,
                "is_one_time": True,
            },
        )

    def _register_interval_job(
        self,
        job_id: int,
        telegram_user_id: int,
        template_id: str,
        target_chat_id: int,
        interval_minutes: int,
    ) -> None:
        self.scheduler.add_job(
            self._execute_scheduled_post,
            trigger=IntervalTrigger(minutes=interval_minutes, timezone=self.tz),
            id=f"sched_{job_id}",
            replace_existing=True,
            kwargs={
                "job_id": job_id,
                "telegram_user_id": telegram_user_id,
                "template_id": template_id,
                "target_chat_id": target_chat_id,
                "is_one_time": False,
            },
        )

    async def _execute_scheduled_post(
        self,
        job_id: int,
        telegram_user_id: int,
        template_id: str,
        target_chat_id: int,
        is_one_time: bool,
    ) -> None:
        client = self.active_clients.get(telegram_user_id)
        if client is None:
            logger.warning(
                "Skipping scheduled job %s: userbot %s is not active.",
                job_id,
                telegram_user_id,
            )
            return

        if not await self._check_account_entitlement(telegram_user_id, feature="schedules"):
            logger.info(
                "Blocked scheduled job %s for user=%s: plan expired or schedules locked.",
                job_id,
                telegram_user_id,
            )
            return

        template = await self._get_template_cached(telegram_user_id, template_id)
        if not template:
            logger.warning(
                "Skipping scheduled job %s: template %s not found.",
                job_id,
                template_id,
            )
            if is_one_time:
                await self.db.deactivate_scheduled_post(job_id, telegram_user_id)
            return

        try:
            await send_template_message(client, target_chat_id, template)
        except DEAD_SESSION_ERRORS as exc:
            await self.handle_session_revoked(
                telegram_user_id,
                f"Scheduled post {job_id}: {type(exc).__name__}",
            )
            return
        except Exception as exc:
            logger.warning(
                "Scheduled job %s failed for user=%s -> chat=%s: %s",
                job_id,
                telegram_user_id,
                target_chat_id,
                exc,
            )
            return

        logger.info(
            "Executed scheduled job %s -> chat=%s template=%s (user=%s)",
            job_id,
            target_chat_id,
            template_id,
            telegram_user_id,
        )

        if is_one_time:
            await self.db.deactivate_scheduled_post(job_id, telegram_user_id)

    # -- Handler Registration --

    def _attach_handlers(self, client: Client, telegram_user_id: int) -> None:
        async def _guarded(label: str, coro: Any) -> None:
            try:
                await coro
            except DEAD_SESSION_ERRORS as exc:
                await self.handle_session_revoked(
                    telegram_user_id,
                    f"{label}: {type(exc).__name__}",
                )
            except Exception as exc:
                logger.warning("[%s] Handler error for user=%s: %s", label, telegram_user_id, exc)

        async def _on_saved_command(c: Client, m: Message) -> None:
            await _guarded("SAVED_CMD", self._handle_saved_messages_command(c, m, telegram_user_id))

        async def _on_mention(c: Client, m: Message) -> None:
            await _guarded("MENTION", self._handle_mention(c, m, telegram_user_id))

        async def _on_welcome(c: Client, m: Message) -> None:
            await _guarded("WELCOME", self._handle_welcome(c, m, telegram_user_id))

        async def _on_keyword(c: Client, m: Message) -> None:
            await _guarded("KEYWORD", self._handle_keyword_reply(c, m, telegram_user_id))

        async def _on_offline(c: Client, m: Message) -> None:
            await _guarded("OFFLINE", self._handle_offline(c, m, telegram_user_id))

        async def _on_user_status(c: Client, user: User) -> None:
            if user and getattr(user, "id", None) == telegram_user_id:
                is_online = getattr(user, "status", None) == UserStatus.ONLINE
                self._online_status_cache[telegram_user_id] = (
                    is_online,
                    time.monotonic(),
                )
                logger.debug(
                    "[STATUS] Self status update for user=%s -> online=%s",
                    telegram_user_id,
                    is_online,
                )

        dm_filter = (
            filters.private
            & filters.incoming
            & ~filters.me
            & ~filters.bot
            & ~filters.service
        )

        # Group 0: Saved Messages control plane
        client.add_handler(
            MessageHandler(
                _on_saved_command,
                filters.me & filters.chat("me") & filters.text,
            ),
            group=0,
        )

        # Group 0 (UserStatus): Track self online/offline status for auto-offline mode
        client.add_handler(
            UserStatusHandler(_on_user_status),
            group=0,
        )

        # Group 1: Mention auto-reply
        client.add_handler(
            MessageHandler(
                _on_mention,
                filters.mentioned & ~filters.me,
            ),
            group=1,
        )

        # Group 2: Welcome DM auto-reply (first-time incoming private DM)
        client.add_handler(
            MessageHandler(
                _on_welcome,
                dm_filter,
            ),
            group=2,
        )

        # Group 3: Keyword custom text auto-reply
        client.add_handler(
            MessageHandler(
                _on_keyword,
                ~filters.me & filters.text,
            ),
            group=3,
        )

        # Group 4: Offline/Away DM auto-reply (fallback if Welcome & Keyword did not reply)
        client.add_handler(
            MessageHandler(
                _on_offline,
                dm_filter,
            ),
            group=4,
        )

        # Group 5: Autonomous AI Agent incoming message listener (non-blocking)
        async def _on_ai_agent_incoming(c: Client, m: Message) -> None:
            if self._agent_engine is None:
                return
            if not m.chat or not m.from_user:
                return
            if getattr(m.from_user, "is_bot", False) or getattr(m.from_user, "is_support", False):
                return
            sender_id = int(m.from_user.id)
            if sender_id == telegram_user_id or sender_id in TELEGRAM_SYSTEM_USER_IDS:
                return
            text = (m.text or m.caption or "").strip()
            if not text:
                return
            is_private = m.chat.type == ChatType.PRIVATE
            if not is_private and not getattr(m, "mentioned", False):
                return
            if (telegram_user_id, int(m.chat.id), int(m.id)) in self._replied_messages:
                return

            if telegram_user_id not in self._owner_id_cache:
                try:
                    self._owner_id_cache[telegram_user_id] = await self.db.get_account_owner_id(
                        telegram_user_id
                    )
                except Exception:
                    return
            owner_id = self._owner_id_cache.get(telegram_user_id)
            if owner_id is None:
                return

            if self.cache is not None and hasattr(self.cache, "acquire_agent_dedup"):
                got_lock = await self.cache.acquire_agent_dedup(
                    int(owner_id), int(m.chat.id), int(m.id), ttl=120
                )
                if not got_lock:
                    return

            sender_name = (
                " ".join(
                    filter(
                        None,
                        [
                            getattr(m.from_user, "first_name", ""),
                            getattr(m.from_user, "last_name", ""),
                        ],
                    )
                ).strip()
                or getattr(m.from_user, "username", None)
                or str(sender_id)
            )
            asyncio.create_task(
                self._agent_engine.run_autonomous_incoming(
                    owner_user_id=int(owner_id),
                    telegram_user_id=telegram_user_id,
                    chat_id=int(m.chat.id),
                    chat_username=getattr(m.chat, "username", None),
                    is_private=is_private,
                    sender_name=sender_name,
                    message_id=int(m.id),
                    text=text,
                )
            )

        client.add_handler(
            MessageHandler(
                _on_ai_agent_incoming,
                (dm_filter | (filters.mentioned & ~filters.me & ~filters.bot)) & (filters.text | filters.caption),
            ),
            group=5,
        )
        logger.debug("Attached async message, status & AI agent handlers for user_id=%s", telegram_user_id)

    # -- Automation Handlers --

    @staticmethod
    def _is_valid_dm_sender(message: Message, telegram_user_id: int) -> int | None:
        """Return sender_id if this incoming DM is from a real human peer, else None."""
        if not message.chat or not message.from_user:
            return None
        if getattr(message.from_user, "is_bot", False):
            return None
        if getattr(message.from_user, "is_support", False):
            return None
        sender_id = int(message.from_user.id)
        if sender_id == telegram_user_id or sender_id in TELEGRAM_SYSTEM_USER_IDS:
            return None
        return sender_id

    async def _is_account_offline(self, client: Client, telegram_user_id: int) -> bool:
        """Check whether the userbot account is offline using UserStatusHandler / 20s TTL-cached get_me()."""
        now = time.monotonic()
        cached = self._online_status_cache.get(telegram_user_id)
        if cached is not None and (now - cached[1]) < ONLINE_STATUS_CACHE_TTL_SECONDS:
            return not cached[0]

        try:
            me = await client.get_me()
            is_online = getattr(me, "status", None) == UserStatus.ONLINE
            self._online_status_cache[telegram_user_id] = (is_online, time.monotonic())
            return not is_online
        except Exception as exc:
            logger.warning(
                "[OFFLINE] Failed to check online status via get_me() for user=%s (failing closed): %s",
                telegram_user_id,
                exc,
            )
            return False

    async def _handle_mention(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        enabled, template_id = self._mention_cache.get(telegram_user_id, (False, None))
        if not enabled or not template_id or not message.chat:
            logger.debug(
                "[MENTION] Ignored for user=%s (enabled=%s, template_id=%s)",
                telegram_user_id,
                enabled,
                template_id,
            )
            return

        if not await self._check_account_entitlement(telegram_user_id, feature="auto_replies"):
            return

        key = (telegram_user_id, message.chat.id)
        now = time.monotonic()
        last_sent = self._mention_cooldowns.get(key)
        if last_sent is not None and (now - last_sent) < MENTION_COOLDOWN_SECONDS:
            logger.debug(
                "[MENTION] Cooldown active for user=%s chat=%s",
                telegram_user_id,
                message.chat.id,
            )
            return

        template = await self._get_template_cached(telegram_user_id, template_id)
        if not template:
            logger.warning(
                "[MENTION] Template %s missing for user=%s",
                template_id,
                telegram_user_id,
            )
            return

        self._mention_cooldowns[key] = now
        self._replied_messages.append((telegram_user_id, message.chat.id, message.id))
        logger.info(
            "[MENTION] Replying in chat=%s msg=%s with template=%s (user=%s)",
            message.chat.id,
            message.id,
            template_id,
            telegram_user_id,
        )
        await send_template_message(
            client,
            message.chat.id,
            template,
            reply_to_message_id=message.id,
        )

    async def _handle_welcome(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        enabled, template_id = self._welcome_cache.get(telegram_user_id, (False, None))
        if not enabled or not template_id:
            return

        sender_id = self._is_valid_dm_sender(message, telegram_user_id)
        if sender_id is None:
            return

        if not await self._check_account_entitlement(telegram_user_id, feature="auto_replies"):
            return

        msg_key = (telegram_user_id, message.chat.id, message.id)
        if msg_key in self._replied_messages:
            return

        welcomed_set = self._welcomed_users_cache.setdefault(telegram_user_id, set())
        if sender_id in welcomed_set:
            return

        # Optimistic burst-safe reservation before any await
        welcomed_set.add(sender_id)
        self._replied_messages.append(msg_key)

        template = await self._get_template_cached(telegram_user_id, template_id)
        if not template:
            welcomed_set.discard(sender_id)
            try:
                self._replied_messages.remove(msg_key)
            except ValueError:
                pass
            logger.warning(
                "[WELCOME] Template %s missing for user=%s",
                template_id,
                telegram_user_id,
            )
            return

        logger.info(
            "[WELCOME] Sending welcome template=%s to sender=%s msg=%s (user=%s)",
            template_id,
            sender_id,
            message.id,
            telegram_user_id,
        )
        sent = await send_template_message(
            client,
            message.chat.id,
            template,
            reply_to_message_id=message.id,
        )
        if sent is not None:
            try:
                await self.db.mark_user_welcomed(telegram_user_id, sender_id)
            except Exception as exc:
                logger.warning(
                    "[WELCOME] Failed to persist welcomed sender=%s for user=%s: %s",
                    sender_id,
                    telegram_user_id,
                    exc,
                )
        else:
            # Rollback cache entry if Telegram send failed (e.g. FloodWait)
            welcomed_set.discard(sender_id)
            try:
                self._replied_messages.remove(msg_key)
            except ValueError:
                pass

    async def _handle_keyword_reply(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        if not message.text or not message.chat:
            return

        # Avoid double-replying if Mention or Welcome already answered this exact message
        if (telegram_user_id, message.chat.id, message.id) in self._replied_messages:
            return

        rules = self._keyword_cache.get(telegram_user_id)
        if not rules:
            return

        if not await self._check_account_entitlement(telegram_user_id, feature="auto_replies"):
            return

        incoming_lower = message.text.lower()
        now = time.monotonic()

        for rule in rules:
            trigger = rule.get("trigger_text", "")
            if not trigger:
                continue
            trigger_lower = trigger.lower()
            if trigger_lower in incoming_lower:
                cd_key = (telegram_user_id, message.chat.id, trigger_lower)
                last_sent = self._keyword_cooldowns.get(cd_key)
                if last_sent is not None and (now - last_sent) < KEYWORD_COOLDOWN_SECONDS:
                    logger.debug(
                        "[KEYWORD] Cooldown active for user=%s chat=%s trigger=%r",
                        telegram_user_id,
                        message.chat.id,
                        trigger,
                    )
                    return

                template = await self._get_template_cached(
                    telegram_user_id, rule.get("template_id")
                )
                if not template:
                    continue

                self._keyword_cooldowns[cd_key] = now
                self._replied_messages.append((telegram_user_id, message.chat.id, message.id))
                logger.info(
                    "[KEYWORD] Matched %r in chat=%s msg=%s -> template=%s (user=%s)",
                    trigger,
                    message.chat.id,
                    message.id,
                    rule.get("template_id"),
                    telegram_user_id,
                )
                await send_template_message(
                    client,
                    message.chat.id,
                    template,
                    reply_to_message_id=message.id,
                )
                return

    async def _handle_offline(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        enabled, mode, template_id, cooldown_s = self._offline_cache.get(
            telegram_user_id,
            (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS),
        )
        if not enabled or not template_id:
            return

        sender_id = self._is_valid_dm_sender(message, telegram_user_id)
        if sender_id is None:
            return

        if not await self._check_account_entitlement(telegram_user_id, feature="auto_replies"):
            return

        msg_key = (telegram_user_id, message.chat.id, message.id)
        if msg_key in self._replied_messages:
            return

        cd_key = (telegram_user_id, sender_id)
        now = time.monotonic()
        last_sent = self._offline_cooldowns.get(cd_key)
        if last_sent is not None and (now - last_sent) < cooldown_s:
            logger.debug(
                "[OFFLINE] Cooldown active for user=%s sender=%s",
                telegram_user_id,
                sender_id,
            )
            return

        if mode == "auto":
            if not await self._is_account_offline(client, telegram_user_id):
                return
            # Re-check after await in case another message raced
            now = time.monotonic()
            if msg_key in self._replied_messages:
                return
            last_sent = self._offline_cooldowns.get(cd_key)
            if last_sent is not None and (now - last_sent) < cooldown_s:
                return

        template = await self._get_template_cached(telegram_user_id, template_id)
        if not template:
            logger.warning(
                "[OFFLINE] Template %s missing for user=%s",
                template_id,
                telegram_user_id,
            )
            return

        # Re-check and reserve synchronously before await send_template_message
        now = time.monotonic()
        if msg_key in self._replied_messages:
            return
        last_sent = self._offline_cooldowns.get(cd_key)
        if last_sent is not None and (now - last_sent) < cooldown_s:
            return

        self._offline_cooldowns[cd_key] = now
        self._replied_messages.append(msg_key)
        logger.info(
            "[OFFLINE] Sending offline[%s] template=%s to sender=%s msg=%s (user=%s)",
            mode,
            template_id,
            sender_id,
            message.id,
            telegram_user_id,
        )
        await send_template_message(
            client,
            message.chat.id,
            template,
            reply_to_message_id=message.id,
        )

    # -- Saved Messages Command Router --

    @staticmethod
    def _format_emoji_summary(entities_json: list[dict[str, Any]] | None) -> str:
        emoji_ids = extract_custom_emoji_ids(entities_json)
        if not emoji_ids:
            return "Custom Emojis: 0"
        return f"Custom Emojis: {len(emoji_ids)} (IDs: {', '.join(emoji_ids)})"

    async def _resolve_template_from_command(
        self,
        message: Message,
        telegram_user_id: int,
        usage_text: str,
    ) -> dict[str, Any] | None:
        """Resolve a template from `<TEMPLATE_ID>`, inline text with entities, or a replied message."""
        full_text = message.text or ""
        cmd_token = full_text.split(maxsplit=1)[0]
        start_idx = find_payload_start(full_text, len(cmd_token))

        if start_idx < len(full_text):
            raw_arg = full_text[start_idx:].strip()
            candidate_id = raw_arg.upper()
            if TEMPLATE_ID_RE.match(candidate_id):
                tpl = await self._get_template_cached(telegram_user_id, candidate_id)
                if not tpl:
                    await message.reply_text(
                        f"Template {candidate_id} not found. Create it first with /new.",
                        parse_mode=ParseMode.DISABLED,
                    )
                    return None
                return tpl

            payload_text, entities_json = serialize_entities_with_offset(
                full_text, message.entities, start_char_idx=start_idx
            )
        elif message.reply_to_message:
            replied = message.reply_to_message
            src_text = replied.text or replied.caption or ""
            src_entities = replied.entities or replied.caption_entities
            if not src_text.strip():
                await message.reply_text(
                    "The replied message has no text or caption to save.",
                    parse_mode=ParseMode.DISABLED,
                )
                return None
            payload_text, entities_json = serialize_entities_with_offset(
                src_text, src_entities, start_char_idx=0
            )
        else:
            await message.reply_text(usage_text, parse_mode=ParseMode.DISABLED)
            return None

        if not payload_text:
            await message.reply_text(
                "Template text cannot be empty.", parse_mode=ParseMode.DISABLED
            )
            return None

        tpl = await self.db.create_template(telegram_user_id, payload_text, entities_json)
        self._template_cache.setdefault(telegram_user_id, {})[tpl["id"]] = tpl
        return tpl

    async def _handle_saved_messages_command(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        text = message.text or ""

        # If user is in the middle of the interactive Campaign Wizard, handle replies
        if telegram_user_id in self._campaign_wizards:
            if text.strip().lower() == "/cancel":
                self._campaign_wizards.pop(telegram_user_id, None)
                await message.reply_text(
                    "Campaign creation cancelled.", parse_mode=ParseMode.DISABLED
                )
                return
            if not text.startswith("/"):
                try:
                    await self._handle_campaign_wizard_step(client, message, telegram_user_id)
                except Exception as exc:
                    logger.exception("Error in campaign wizard for user %s: %s", telegram_user_id, exc)
                    self._campaign_wizards.pop(telegram_user_id, None)
                    await message.reply_text(
                        f"Campaign wizard error: {exc}\nWizard reset. Run /new_campaign to try again.",
                        parse_mode=ParseMode.DISABLED,
                    )
                return

        if not text.startswith("/"):
            return

        parts = text.split(maxsplit=1)
        cmd = parts[0].lower()
        logger.info(
            "[CMD] Received %s from Saved Messages (user=%s, msg_id=%s)",
            cmd,
            telegram_user_id,
            message.id,
        )

        try:
            if cmd == "/help":
                await self._cmd_help(message)
            elif cmd == "/ping":
                await self._cmd_ping(message)
            elif cmd == "/status":
                await self._cmd_status(client, message, telegram_user_id)
            elif cmd == "/preview":
                await self._cmd_preview_template(client, message, telegram_user_id)
            elif cmd == "/new":
                await self._cmd_new_template(client, message, telegram_user_id)
            elif cmd == "/templates":
                await self._cmd_list_templates(message, telegram_user_id)
            elif cmd == "/del_template":
                await self._cmd_del_template(message, telegram_user_id)
            elif cmd == "/set_mention":
                await self._cmd_set_mention(client, message, telegram_user_id)
            elif cmd == "/mention_off":
                await self._cmd_mention_off(message, telegram_user_id)
            elif cmd == "/set_welcome":
                await self._cmd_set_welcome(client, message, telegram_user_id)
            elif cmd == "/welcome":
                await self._cmd_welcome_status(client, message, telegram_user_id)
            elif cmd == "/welcome_on":
                await self._cmd_welcome_on(message, telegram_user_id)
            elif cmd == "/welcome_off":
                await self._cmd_welcome_off(message, telegram_user_id)
            elif cmd == "/welcome_reset":
                await self._cmd_welcome_reset(message, telegram_user_id)
            elif cmd == "/set_offline":
                await self._cmd_set_offline(client, message, telegram_user_id)
            elif cmd == "/offline":
                await self._cmd_offline(client, message, telegram_user_id)
            elif cmd == "/offline_on":
                await self._cmd_offline_on(message, telegram_user_id, mode="manual")
            elif cmd == "/offline_off":
                await self._cmd_offline_off(message, telegram_user_id)
            elif cmd == "/schedule":
                await self._cmd_schedule_onetime(message, telegram_user_id)
            elif cmd == "/schedule_every":
                await self._cmd_schedule_every(message, telegram_user_id)
            elif cmd == "/schedules":
                await self._cmd_list_schedules(message, telegram_user_id)
            elif cmd == "/cancel_schedule":
                await self._cmd_cancel_schedule(message, telegram_user_id)
            elif cmd == "/set_reply":
                await self._cmd_set_reply(message, telegram_user_id)
            elif cmd == "/list_replies":
                await self._cmd_list_replies(message, telegram_user_id)
            elif cmd == "/del_reply":
                await self._cmd_del_reply(message, telegram_user_id)
            elif cmd == "/new_campaign":
                await self._cmd_new_campaign(client, message, telegram_user_id)
            elif cmd == "/cancel":
                await message.reply_text(
                    "No active setup wizard to cancel.", parse_mode=ParseMode.DISABLED
                )
            elif cmd == "/campaigns":
                await self._cmd_list_campaigns(message, telegram_user_id)
            elif cmd == "/campaign_start":
                await self._cmd_campaign_start(client, message, telegram_user_id)
            elif cmd == "/campaign_pause":
                await self._cmd_campaign_pause(message, telegram_user_id)
            elif cmd == "/campaign_block":
                await self._cmd_campaign_block(message, telegram_user_id)
            elif cmd == "/campaign_unblock":
                await self._cmd_campaign_unblock(message, telegram_user_id)
            elif cmd == "/campaign_groups":
                await self._cmd_campaign_groups(message, telegram_user_id)
            elif cmd == "/campaign_rescan":
                await self._cmd_campaign_rescan(client, message, telegram_user_id)
            elif cmd == "/campaign_del":
                await self._cmd_campaign_del(message, telegram_user_id)
            elif cmd == "/scan_groups":
                await self._cmd_scan_groups(client, message, telegram_user_id)
            else:
                logger.debug("[CMD] Unknown command %s from user=%s", cmd, telegram_user_id)
                await message.reply_text(
                    f"Unknown command '{cmd}'. Send /help to see all available commands.",
                    parse_mode=ParseMode.DISABLED,
                )
        except Exception as exc:
            logger.exception("Error handling command %s for user %s: %s", cmd, telegram_user_id, exc)
            await message.reply_text(
                f"Command failed: {exc}", parse_mode=ParseMode.DISABLED
            )

    async def _cmd_help(self, message: Message) -> None:
        help_text = (
            "Userbot Automation Commands (Saved Messages Only)\n"
            "=================================================\n\n"
            "System:\n"
            "• /status — Show live account, session source, automation & campaign stats\n"
            "• /ping — Check bot response latency\n"
            "• /help — Show this command reference\n\n"
            "Templates (Premium Custom Emojis Supported):\n"
            "• /new <text with emojis> — Save a new template (or reply to any message with /new)\n"
            "• /templates — List all saved templates & emoji counts\n"
            "• /preview <TEMPLATE_ID> — Preview a saved template with emojis\n"
            "• /del_template <TEMPLATE_ID> — Delete a template\n\n"
            "Campaigns (Buy/Sell & Folder Group Broadcasts):\n"
            "• /new_campaign — Start step-by-step Campaign Wizard (/cancel to abort)\n"
            "• /campaigns — List all campaigns, status & sent/failed stats\n"
            "• /campaign_start <CMP_ID> — Launch or resume a campaign (run multiple at once)\n"
            "• /campaign_pause <CMP_ID> — Pause a running campaign\n"
            "• /campaign_block <CMP_ID> — Stop & block a campaign\n"
            "• /campaign_unblock <CMP_ID> — Unblock a blocked campaign\n"
            "• /campaign_groups <CMP_ID> — View extracted public & private groups for a campaign\n"
            "• /campaign_rescan <CMP_ID> — Re-scan & refresh matched groups for a campaign\n"
            "• /campaign_del <CMP_ID> — Stop & delete a campaign\n"
            "• /scan_groups [kw1, kw2] — Scan Buy/Sell (or custom) groups & Telegram folders\n\n"
            "Mention Auto-Reply:\n"
            "• /set_mention <TEMPLATE_ID | text | reply> — Enable mention auto-reply\n"
            "• /mention_off — Disable mention auto-reply\n\n"
            "Welcome DM Auto-Reply (First-Time Incoming DMs):\n"
            "• /set_welcome <TEMPLATE_ID | text | reply> — Set & enable welcome DM\n"
            "• /welcome — Show welcome status, emoji IDs & preview\n"
            "• /welcome_on — Re-enable welcome DM with saved template\n"
            "• /welcome_off — Disable welcome DM\n"
            "• /welcome_reset [SENDER_USER_ID] — Reset welcomed users (all or one user)\n\n"
            "Offline / Away DM Auto-Reply:\n"
            "• /set_offline <TEMPLATE_ID | text | reply> — Set & enable offline DM\n"
            "• /offline — Show offline status, mode, cooldown & preview\n"
            "• /offline on (or /offline_on) — Enable manual offline mode\n"
            "• /offline auto — Enable automatic Telegram offline detection\n"
            "• /offline off (or /offline_off) — Disable offline auto-reply\n"
            "• /offline cooldown <SECONDS> — Set per-sender cooldown (10–86400s)\n\n"
            "Scheduled Posts:\n"
            f"• /schedule <TEMPLATE_ID> <CHAT_ID> <YYYY-MM-DD> <HH:MM> — One-time post ({self.tz.key})\n"
            "• /schedule_every <TEMPLATE_ID> <CHAT_ID> <MINUTES> — Recurring post\n"
            "• /schedules — List active scheduled jobs\n"
            "• /cancel_schedule <JOB_ID> — Cancel & remove a scheduled job\n\n"
            "Keyword Auto-Reply:\n"
            "• /set_reply <keyword> | <TEMPLATE_ID> — Bind keyword to a template\n"
            "• /set_reply <keyword> | <text with emojis> — Bind keyword to inline custom text\n"
            "• /list_replies — List all keyword auto-reply rules\n"
            "• /del_reply <keyword> — Delete a keyword rule"
        )
        await message.reply_text(help_text, parse_mode=ParseMode.DISABLED)

    async def _cmd_ping(self, message: Message) -> None:
        start = time.monotonic()
        sent = await message.reply_text("Pong!", parse_mode=ParseMode.DISABLED)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        await sent.edit_text(f"Pong! ({elapsed_ms} ms)", parse_mode=ParseMode.DISABLED)

    async def _cmd_status(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        me = await client.get_me()
        meta = self.session_metadata.get(telegram_user_id, {})
        source = meta.get("source", "user_sessions")
        label = meta.get("label")
        source_display = f"{source} ({label})" if label else source

        mention_enabled, mention_tpl = self._mention_cache.get(telegram_user_id, (False, None))
        welcome_enabled, welcome_tpl = self._welcome_cache.get(telegram_user_id, (False, None))
        welcomed_count = len(self._welcomed_users_cache.get(telegram_user_id, set()))
        offline_enabled, offline_mode, offline_tpl, offline_cd = self._offline_cache.get(
            telegram_user_id, (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS)
        )
        tpl_count = len(self._template_cache.get(telegram_user_id, {}))
        kw_count = len(self._keyword_cache.get(telegram_user_id, []))
        active_jobs = await self.db.list_active_scheduled_posts(telegram_user_id)
        running_campaigns = sum(
            1
            for owner_id, task in self._campaign_tasks.values()
            if owner_id == telegram_user_id and not task.done()
        )

        offline_display = (
            f"ON [{offline_mode}] ({offline_tpl}, cooldown {offline_cd}s)"
            if offline_enabled
            else f"OFF (mode: {offline_mode}, cooldown {offline_cd}s)"
        )

        status_text = (
            "Userbot Status (Kurigram 2.2.27)\n"
            "=================================\n"
            f"Account: {me.first_name or ''} (@{me.username or 'none'}) [{me.id}]\n"
            f"Session Source: {source_display}\n"
            f"Mention Auto-Reply: {'ON (' + str(mention_tpl) + ')' if mention_enabled else 'OFF'}\n"
            f"Welcome Auto-Reply: {'ON (' + str(welcome_tpl) + f', welcomed: {welcomed_count})' if welcome_enabled else f'OFF (welcomed: {welcomed_count})'}\n"
            f"Offline Auto-Reply: {offline_display}\n"
            f"Running Campaigns: {running_campaigns}\n"
            f"Saved Templates: {tpl_count}\n"
            f"Keyword Rules: {kw_count}\n"
            f"Active Schedules: {len(active_jobs)}\n"
            f"Timezone: {self.tz.key}\n"
            f"Active Clients on Server: {len(self.active_clients)}"
        )
        await message.reply_text(status_text, parse_mode=ParseMode.DISABLED)

    async def _cmd_preview_template(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /preview <TEMPLATE_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        tpl_id = parts[1].strip().upper()
        tpl = await self._get_template_cached(telegram_user_id, tpl_id)
        if not tpl:
            await message.reply_text(
                f"Template {tpl_id} not found.", parse_mode=ParseMode.DISABLED
            )
            return

        await send_template_message(client, "me", tpl)

    async def _cmd_new_template(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        full_text = message.text or ""
        cmd_token = full_text.split(maxsplit=1)[0]
        start_idx = find_payload_start(full_text, len(cmd_token))

        if start_idx < len(full_text):
            payload_text, entities_json = serialize_entities_with_offset(
                full_text, message.entities, start_char_idx=start_idx
            )
        elif message.reply_to_message:
            replied = message.reply_to_message
            src_text = replied.text or replied.caption or ""
            src_entities = replied.entities or replied.caption_entities
            if not src_text.strip():
                await message.reply_text(
                    "The replied message has no text or caption to save.",
                    parse_mode=ParseMode.DISABLED,
                )
                return
            payload_text, entities_json = serialize_entities_with_offset(
                src_text, src_entities, start_char_idx=0
            )
        else:
            await message.reply_text(
                "Usage: /new <message text with custom emojis>\n"
                "Or reply to any message in Saved Messages with /new.",
                parse_mode=ParseMode.DISABLED,
            )
            return

        if not payload_text:
            await message.reply_text(
                "Template text cannot be empty.", parse_mode=ParseMode.DISABLED
            )
            return

        tpl = await self.db.create_template(telegram_user_id, payload_text, entities_json)
        self._template_cache.setdefault(telegram_user_id, {})[tpl["id"]] = tpl
        emoji_summary = self._format_emoji_summary(entities_json)

        await message.reply_text(
            f"Template saved!\n"
            f"ID: {tpl['id']}\n"
            f"{emoji_summary}\n"
            f"Total Entities: {len(entities_json)}\n\n"
            f"Preview below:",
            parse_mode=ParseMode.DISABLED,
        )
        await send_template_message(client, "me", tpl)

    async def _cmd_list_templates(self, message: Message, telegram_user_id: int) -> None:
        templates = await self.db.list_templates(telegram_user_id)
        self._template_cache[telegram_user_id] = {t["id"]: t for t in templates}

        if not templates:
            await message.reply_text(
                "No templates saved yet. Use /new <text> to create one.",
                parse_mode=ParseMode.DISABLED,
            )
            return

        lines = [f"Saved Templates ({len(templates)}):"]
        for tpl in templates:
            emoji_cnt = count_custom_emojis(tpl.get("entities_json"))
            preview = tpl["text"].replace("\n", " ")
            if len(preview) > 45:
                preview = preview[:42] + "..."
            lines.append(f"• {tpl['id']} | Emojis: {emoji_cnt} | {preview}")

        await message.reply_text("\n".join(lines), parse_mode=ParseMode.DISABLED)

    async def _cmd_del_template(self, message: Message, telegram_user_id: int) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /del_template <TEMPLATE_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        tpl_id = parts[1].strip().upper()
        deleted = await self.db.delete_template(telegram_user_id, tpl_id)
        self._template_cache.setdefault(telegram_user_id, {}).pop(tpl_id, None)

        if deleted:
            await message.reply_text(
                f"Deleted template {tpl_id}.", parse_mode=ParseMode.DISABLED
            )
        else:
            await message.reply_text(
                f"Template {tpl_id} not found.", parse_mode=ParseMode.DISABLED
            )

    async def _cmd_set_mention(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        usage = (
            "Usage:\n"
            "• /set_mention <TEMPLATE_ID>\n"
            "• /set_mention <custom text with emojis>\n"
            "• Or reply to any message in Saved Messages with /set_mention"
        )
        tpl = await self._resolve_template_from_command(message, telegram_user_id, usage)
        if not tpl:
            return

        template_id = tpl["id"]
        await self.db.set_mention_config(
            telegram_user_id, enabled=True, template_id=template_id
        )
        self._mention_cache[telegram_user_id] = (True, template_id)
        emoji_summary = self._format_emoji_summary(tpl.get("entities_json"))

        await message.reply_text(
            f"Mention auto-reply ENABLED!\n"
            f"Template: {template_id}\n"
            f"{emoji_summary}\n"
            f"Cooldown: {int(MENTION_COOLDOWN_SECONDS)}s per chat\n\n"
            f"Preview below:",
            parse_mode=ParseMode.DISABLED,
        )
        await send_template_message(client, "me", tpl)

    async def _cmd_mention_off(self, message: Message, telegram_user_id: int) -> None:
        await self.db.set_mention_config(telegram_user_id, enabled=False)
        _, current_tpl = self._mention_cache.get(telegram_user_id, (False, None))
        self._mention_cache[telegram_user_id] = (False, current_tpl)
        await message.reply_text(
            "Mention auto-reply DISABLED.", parse_mode=ParseMode.DISABLED
        )

    # -- Welcome DM Commands --

    async def _cmd_set_welcome(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        usage = (
            "Usage:\n"
            "• /set_welcome <TEMPLATE_ID>\n"
            "• /set_welcome <welcome text with custom emojis>\n"
            "• Or reply to any message in Saved Messages with /set_welcome"
        )
        tpl = await self._resolve_template_from_command(message, telegram_user_id, usage)
        if not tpl:
            return

        template_id = tpl["id"]
        await self.db.set_welcome_config(
            telegram_user_id, enabled=True, template_id=template_id
        )
        self._welcome_cache[telegram_user_id] = (True, template_id)
        emoji_summary = self._format_emoji_summary(tpl.get("entities_json"))

        await message.reply_text(
            f"Welcome DM auto-reply ENABLED!\n"
            f"Template: {template_id}\n"
            f"{emoji_summary}\n\n"
            f"Preview below:",
            parse_mode=ParseMode.DISABLED,
        )
        await send_template_message(client, "me", tpl)

    async def _cmd_welcome_status(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        enabled, template_id = self._welcome_cache.get(telegram_user_id, (False, None))
        welcomed_count = len(self._welcomed_users_cache.get(telegram_user_id, set()))
        tpl = (
            await self._get_template_cached(telegram_user_id, template_id)
            if template_id
            else None
        )
        emoji_summary = (
            self._format_emoji_summary(tpl.get("entities_json"))
            if tpl
            else "Custom Emojis: 0"
        )
        status_text = (
            f"Welcome DM Auto-Reply\n"
            f"Status: {'ON' if enabled else 'OFF'}\n"
            f"Template: {template_id or 'None'}\n"
            f"{emoji_summary}\n"
            f"Welcomed Users: {welcomed_count}"
        )
        if tpl:
            status_text += "\n\nPreview below:"
        await message.reply_text(status_text, parse_mode=ParseMode.DISABLED)
        if tpl:
            await send_template_message(client, "me", tpl)

    async def _cmd_welcome_on(self, message: Message, telegram_user_id: int) -> None:
        _, template_id = self._welcome_cache.get(telegram_user_id, (False, None))
        if not template_id:
            await message.reply_text(
                "No welcome template configured yet. Use /set_welcome <TEMPLATE_ID | text> first.",
                parse_mode=ParseMode.DISABLED,
            )
            return
        await self.db.set_welcome_config(telegram_user_id, enabled=True)
        self._welcome_cache[telegram_user_id] = (True, template_id)
        await message.reply_text(
            f"Welcome DM auto-reply ENABLED (template: {template_id}).",
            parse_mode=ParseMode.DISABLED,
        )

    async def _cmd_welcome_off(self, message: Message, telegram_user_id: int) -> None:
        await self.db.set_welcome_config(telegram_user_id, enabled=False)
        _, current_tpl = self._welcome_cache.get(telegram_user_id, (False, None))
        self._welcome_cache[telegram_user_id] = (False, current_tpl)
        await message.reply_text(
            "Welcome DM auto-reply DISABLED.", parse_mode=ParseMode.DISABLED
        )

    async def _cmd_welcome_reset(self, message: Message, telegram_user_id: int) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) > 1 and parts[1].strip():
            try:
                sender_id = int(parts[1].strip())
            except ValueError:
                await message.reply_text(
                    "Usage: /welcome_reset [SENDER_USER_ID]\nSENDER_USER_ID must be a numeric user ID.",
                    parse_mode=ParseMode.DISABLED,
                )
                return
            removed = await self.db.reset_welcomed_users(telegram_user_id, sender_id)
            self._welcomed_users_cache.setdefault(telegram_user_id, set()).discard(sender_id)
            await message.reply_text(
                f"Reset welcome history for user {sender_id} (removed {removed} record(s)).",
                parse_mode=ParseMode.DISABLED,
            )
            return

        removed = await self.db.reset_welcomed_users(telegram_user_id)
        self._welcomed_users_cache[telegram_user_id] = set()
        await message.reply_text(
            f"Reset welcome history for all users (removed {removed} record(s)).",
            parse_mode=ParseMode.DISABLED,
        )

    # -- Offline / Away DM Commands --

    async def _cmd_set_offline(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        usage = (
            "Usage:\n"
            "• /set_offline <TEMPLATE_ID>\n"
            "• /set_offline <offline text with custom emojis>\n"
            "• Or reply to any message in Saved Messages with /set_offline"
        )
        tpl = await self._resolve_template_from_command(message, telegram_user_id, usage)
        if not tpl:
            return

        template_id = tpl["id"]
        _, current_mode, _, current_cd = self._offline_cache.get(
            telegram_user_id,
            (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS),
        )
        mode = current_mode if current_mode in ("manual", "auto") else "manual"

        await self.db.set_offline_config(
            telegram_user_id,
            enabled=True,
            mode=mode,
            template_id=template_id,
        )
        self._offline_cache[telegram_user_id] = (True, mode, template_id, current_cd)
        emoji_summary = self._format_emoji_summary(tpl.get("entities_json"))

        await message.reply_text(
            f"Offline auto-reply ENABLED [{mode}]!\n"
            f"Template: {template_id}\n"
            f"{emoji_summary}\n"
            f"Cooldown: {current_cd}s per sender\n\n"
            f"Preview below:",
            parse_mode=ParseMode.DISABLED,
        )
        await send_template_message(client, "me", tpl)

    async def _cmd_offline(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split()
        if len(parts) == 1:
            enabled, mode, template_id, cooldown_s = self._offline_cache.get(
                telegram_user_id,
                (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS),
            )
            tpl = (
                await self._get_template_cached(telegram_user_id, template_id)
                if template_id
                else None
            )
            emoji_summary = (
                self._format_emoji_summary(tpl.get("entities_json"))
                if tpl
                else "Custom Emojis: 0"
            )
            status_label = f"ON [{mode}]" if enabled else f"OFF (mode: {mode})"
            status_text = (
                f"Offline / Away DM Auto-Reply\n"
                f"Status: {status_label}\n"
                f"Template: {template_id or 'None'}\n"
                f"{emoji_summary}\n"
                f"Cooldown: {cooldown_s}s per sender"
            )
            if tpl:
                status_text += "\n\nPreview below:"
            await message.reply_text(status_text, parse_mode=ParseMode.DISABLED)
            if tpl:
                await send_template_message(client, "me", tpl)
            return

        subcmd = parts[1].lower()
        if subcmd == "on":
            await self._cmd_offline_on(message, telegram_user_id, mode="manual")
        elif subcmd == "auto":
            await self._cmd_offline_on(message, telegram_user_id, mode="auto")
        elif subcmd == "off":
            await self._cmd_offline_off(message, telegram_user_id)
        elif subcmd == "cooldown":
            if len(parts) != 3:
                await message.reply_text(
                    f"Usage: /offline cooldown <SECONDS> ({MIN_OFFLINE_COOLDOWN_SECONDS}–{MAX_OFFLINE_COOLDOWN_SECONDS})",
                    parse_mode=ParseMode.DISABLED,
                )
                return
            try:
                seconds = int(parts[2])
            except ValueError:
                await message.reply_text(
                    "SECONDS must be an integer.", parse_mode=ParseMode.DISABLED
                )
                return
            if not (MIN_OFFLINE_COOLDOWN_SECONDS <= seconds <= MAX_OFFLINE_COOLDOWN_SECONDS):
                await message.reply_text(
                    f"Cooldown must be between {MIN_OFFLINE_COOLDOWN_SECONDS} and {MAX_OFFLINE_COOLDOWN_SECONDS} seconds.",
                    parse_mode=ParseMode.DISABLED,
                )
                return
            enabled, mode, template_id, _ = self._offline_cache.get(
                telegram_user_id,
                (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS),
            )
            await self.db.set_offline_config(telegram_user_id, cooldown_seconds=seconds)
            self._offline_cache[telegram_user_id] = (enabled, mode, template_id, seconds)
            await message.reply_text(
                f"Offline auto-reply cooldown updated to {seconds}s per sender.",
                parse_mode=ParseMode.DISABLED,
            )
        else:
            await message.reply_text(
                "Usage:\n"
                "• /offline — Show status\n"
                "• /offline on — Enable manual offline mode\n"
                "• /offline auto — Enable automatic offline detection\n"
                "• /offline off — Disable offline auto-reply\n"
                "• /offline cooldown <SECONDS> — Set cooldown (10–86400s)",
                parse_mode=ParseMode.DISABLED,
            )

    async def _cmd_offline_on(
        self, message: Message, telegram_user_id: int, *, mode: str = "manual"
    ) -> None:
        _, _, template_id, cooldown_s = self._offline_cache.get(
            telegram_user_id,
            (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS),
        )
        if not template_id:
            await message.reply_text(
                "No offline template configured yet. Use /set_offline <TEMPLATE_ID | text> first.",
                parse_mode=ParseMode.DISABLED,
            )
            return
        await self.db.set_offline_config(telegram_user_id, enabled=True, mode=mode)
        self._offline_cache[telegram_user_id] = (True, mode, template_id, cooldown_s)
        await message.reply_text(
            f"Offline auto-reply ENABLED [{mode}] (template: {template_id}, cooldown: {cooldown_s}s).",
            parse_mode=ParseMode.DISABLED,
        )

    async def _cmd_offline_off(self, message: Message, telegram_user_id: int) -> None:
        _, mode, template_id, cooldown_s = self._offline_cache.get(
            telegram_user_id,
            (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS),
        )
        await self.db.set_offline_config(telegram_user_id, enabled=False)
        self._offline_cache[telegram_user_id] = (False, mode, template_id, cooldown_s)
        await message.reply_text(
            "Offline auto-reply DISABLED.", parse_mode=ParseMode.DISABLED
        )

    async def _cmd_schedule_onetime(
        self, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split()
        if len(parts) != 5:
            await message.reply_text(
                f"Usage: /schedule <TEMPLATE_ID> <TARGET_CHAT_ID> <YYYY-MM-DD> <HH:MM>\n"
                f"Timezone: {self.tz.key}",
                parse_mode=ParseMode.DISABLED,
            )
            return

        tpl_id = parts[1].upper()
        try:
            target_chat_id = int(parts[2])
        except ValueError:
            await message.reply_text(
                "TARGET_CHAT_ID must be a numeric chat ID (e.g. -1001234567890).",
                parse_mode=ParseMode.DISABLED,
            )
            return

        try:
            naive_dt = datetime.strptime(f"{parts[3]} {parts[4]}", "%Y-%m-%d %H:%M")
            run_dt = naive_dt.replace(tzinfo=self.tz)
        except ValueError:
            await message.reply_text(
                "Invalid date/time format. Use YYYY-MM-DD HH:MM (24-hour).",
                parse_mode=ParseMode.DISABLED,
            )
            return

        if run_dt <= datetime.now(self.tz):
            await message.reply_text(
                f"Scheduled time must be in the future ({self.tz.key}).",
                parse_mode=ParseMode.DISABLED,
            )
            return

        tpl = await self._get_template_cached(telegram_user_id, tpl_id)
        if not tpl:
            await message.reply_text(
                f"Template {tpl_id} not found.", parse_mode=ParseMode.DISABLED
            )
            return

        row = await self.db.create_scheduled_post(
            telegram_user_id=telegram_user_id,
            template_id=tpl_id,
            target_chat_id=target_chat_id,
            run_at=run_dt,
            interval_minutes=None,
        )
        job_id = int(row["id"])
        self._register_onetime_job(
            job_id=job_id,
            telegram_user_id=telegram_user_id,
            template_id=tpl_id,
            target_chat_id=target_chat_id,
            run_dt=run_dt,
        )

        await message.reply_text(
            f"One-time post scheduled!\n"
            f"Job ID: {job_id}\n"
            f"Template: {tpl_id}\n"
            f"Target Chat: {target_chat_id}\n"
            f"Run At: {run_dt.strftime('%Y-%m-%d %H:%M %Z')}",
            parse_mode=ParseMode.DISABLED,
        )

    async def _cmd_schedule_every(
        self, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split()
        if len(parts) != 4:
            await message.reply_text(
                "Usage: /schedule_every <TEMPLATE_ID> <TARGET_CHAT_ID> <MINUTES>",
                parse_mode=ParseMode.DISABLED,
            )
            return

        tpl_id = parts[1].upper()
        try:
            target_chat_id = int(parts[2])
        except ValueError:
            await message.reply_text(
                "TARGET_CHAT_ID must be a numeric chat ID (e.g. -1001234567890).",
                parse_mode=ParseMode.DISABLED,
            )
            return

        try:
            minutes = int(parts[3])
            if minutes < 1:
                raise ValueError
        except ValueError:
            await message.reply_text(
                "MINUTES must be an integer >= 1.", parse_mode=ParseMode.DISABLED
            )
            return

        tpl = await self._get_template_cached(telegram_user_id, tpl_id)
        if not tpl:
            await message.reply_text(
                f"Template {tpl_id} not found.", parse_mode=ParseMode.DISABLED
            )
            return

        row = await self.db.create_scheduled_post(
            telegram_user_id=telegram_user_id,
            template_id=tpl_id,
            target_chat_id=target_chat_id,
            run_at=None,
            interval_minutes=minutes,
        )
        job_id = int(row["id"])
        self._register_interval_job(
            job_id=job_id,
            telegram_user_id=telegram_user_id,
            template_id=tpl_id,
            target_chat_id=target_chat_id,
            interval_minutes=minutes,
        )

        await message.reply_text(
            f"Recurring post scheduled!\n"
            f"Job ID: {job_id}\n"
            f"Template: {tpl_id}\n"
            f"Target Chat: {target_chat_id}\n"
            f"Interval: every {minutes} minute(s)",
            parse_mode=ParseMode.DISABLED,
        )

    async def _cmd_list_schedules(
        self, message: Message, telegram_user_id: int
    ) -> None:
        rows = await self.db.list_active_scheduled_posts(telegram_user_id)
        if not rows:
            await message.reply_text(
                "No active scheduled jobs.", parse_mode=ParseMode.DISABLED
            )
            return

        lines = [f"Active Scheduled Jobs ({len(rows)}):"]
        for row in rows:
            job_id = row["id"]
            tpl_id = row["template_id"]
            chat_id = row["target_chat_id"]
            if row.get("interval_minutes"):
                timing = f"Every {row['interval_minutes']} min"
            elif row.get("run_at"):
                dt = datetime.fromisoformat(str(row["run_at"]).replace("Z", "+00:00"))
                timing = dt.astimezone(self.tz).strftime("%Y-%m-%d %H:%M %Z")
            else:
                timing = "Unknown"
            lines.append(f"• Job {job_id} | {tpl_id} -> {chat_id} | {timing}")

        await message.reply_text("\n".join(lines), parse_mode=ParseMode.DISABLED)

    async def _cmd_cancel_schedule(
        self, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split()
        if len(parts) != 2:
            await message.reply_text(
                "Usage: /cancel_schedule <JOB_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        try:
            job_id = int(parts[1])
        except ValueError:
            await message.reply_text(
                "JOB_ID must be an integer.", parse_mode=ParseMode.DISABLED
            )
            return

        deleted = await self.db.delete_scheduled_post(job_id, telegram_user_id)
        if deleted:
            sched_id = f"sched_{job_id}"
            if self.scheduler.get_job(sched_id):
                self.scheduler.remove_job(sched_id)
            await message.reply_text(
                f"Cancelled and deleted scheduled job {job_id}.",
                parse_mode=ParseMode.DISABLED,
            )
        else:
            await message.reply_text(
                f"Scheduled job {job_id} not found.", parse_mode=ParseMode.DISABLED
            )

    async def _cmd_set_reply(self, message: Message, telegram_user_id: int) -> None:
        full_text = message.text or ""
        cmd_token = full_text.split(maxsplit=1)[0]
        body_start = find_payload_start(full_text, len(cmd_token))
        pipe_idx = full_text.find("|", body_start)

        if pipe_idx == -1:
            await message.reply_text(
                "Usage:\n"
                "• /set_reply <trigger_keyword> | <TEMPLATE_ID>\n"
                "• /set_reply <trigger_keyword> | <direct reply text with custom emojis>",
                parse_mode=ParseMode.DISABLED,
            )
            return

        trigger_keyword = full_text[body_start:pipe_idx].strip()
        reply_start = find_payload_start(full_text, pipe_idx + 1)

        if not trigger_keyword or reply_start >= len(full_text):
            await message.reply_text(
                "Both trigger keyword and reply template/text are required.",
                parse_mode=ParseMode.DISABLED,
            )
            return

        raw_reply = full_text[reply_start:].strip()
        candidate_id = raw_reply.upper()

        if TEMPLATE_ID_RE.match(candidate_id):
            tpl = await self._get_template_cached(telegram_user_id, candidate_id)
            if not tpl:
                await message.reply_text(
                    f"Template {candidate_id} not found.", parse_mode=ParseMode.DISABLED
                )
                return
            template_id = tpl["id"]
        else:
            payload_text, entities_json = serialize_entities_with_offset(
                full_text, message.entities, start_char_idx=reply_start
            )
            tpl = await self.db.create_template(telegram_user_id, payload_text, entities_json)
            self._template_cache.setdefault(telegram_user_id, {})[tpl["id"]] = tpl
            template_id = tpl["id"]

        await self.db.upsert_keyword_reply(telegram_user_id, trigger_keyword, template_id)
        await self.refresh_user_cache(telegram_user_id)

        await message.reply_text(
            f"Keyword auto-reply saved!\n"
            f"Trigger: {trigger_keyword}\n"
            f"Template: {template_id}",
            parse_mode=ParseMode.DISABLED,
        )

    async def _cmd_list_replies(self, message: Message, telegram_user_id: int) -> None:
        rules = await self.db.list_keyword_replies(telegram_user_id)
        if not rules:
            await message.reply_text(
                "No keyword auto-reply rules configured.", parse_mode=ParseMode.DISABLED
            )
            return

        lines = [f"Keyword Auto-Replies ({len(rules)}):"]
        for rule in rules:
            lines.append(f"• \"{rule['trigger_text']}\" -> {rule['template_id']}")

        await message.reply_text("\n".join(lines), parse_mode=ParseMode.DISABLED)

    async def _cmd_del_reply(self, message: Message, telegram_user_id: int) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /del_reply <trigger_keyword>", parse_mode=ParseMode.DISABLED
            )
            return

        trigger = parts[1].strip()
        deleted = await self.db.delete_keyword_reply(telegram_user_id, trigger)
        await self.refresh_user_cache(telegram_user_id)

        if deleted:
            await message.reply_text(
                f"Deleted keyword rule for \"{trigger}\".",
                parse_mode=ParseMode.DISABLED,
            )
        else:
            await message.reply_text(
                f"No keyword rule found for \"{trigger}\".",
                parse_mode=ParseMode.DISABLED,
            )

    # -----------------------------------------------------------------------
    # Campaign System (Buy/Sell & Folder Discovery, Multi-Campaign Runner, Wizard)
    # -----------------------------------------------------------------------

    async def _get_telegram_folders(self, client: Client) -> list[dict[str, Any]]:
        """Fetch user's Telegram Chat Folders via raw GetDialogFilters."""
        folders: list[dict[str, Any]] = []
        try:
            raw_res = await client.invoke(raw.functions.messages.GetDialogFilters())
        except Exception as exc:
            logger.warning("[CAMPAIGN] Failed to fetch Telegram folders: %s", exc)
            return folders

        filter_items = getattr(raw_res, "filters", raw_res)
        if not isinstance(filter_items, list):
            return folders

        for flt in filter_items:
            flt_id = getattr(flt, "id", None)
            title = _extract_filter_title(getattr(flt, "title", None))
            if flt_id is None or not title:
                continue

            include_ids: set[int] = set()
            for peer in list(getattr(flt, "include_peers", []) or []) + list(
                getattr(flt, "pinned_peers", []) or []
            ):
                cid = _extract_peer_chat_id(peer)
                if cid is not None:
                    include_ids.add(cid)

            exclude_ids: set[int] = set()
            for peer in list(getattr(flt, "exclude_peers", []) or []):
                cid = _extract_peer_chat_id(peer)
                if cid is not None:
                    exclude_ids.add(cid)

            folders.append(
                {
                    "id": int(flt_id),
                    "title": title,
                    "include_ids": include_ids,
                    "exclude_ids": exclude_ids,
                    "include_all_groups": bool(getattr(flt, "groups", False)),
                }
            )
        return folders

    async def _discover_groups(
        self,
        client: Client,
        target_mode: str,
        folder_name: str | None = None,
        keywords: list[str] | None = None,
        max_groups: int = 0,
    ) -> list[dict[str, Any]]:
        """Discover joined public & private groups matching folder and/or Buy/Sell keywords."""
        selected_folder: dict[str, Any] | None = None
        if target_mode in ("folder", "folder_buysell"):
            folders = await self._get_telegram_folders(client)
            target_folder_norm = (folder_name or "").strip().lower()
            for f in folders:
                if f["title"].lower() == target_folder_norm:
                    selected_folder = f
                    break
            if selected_folder is None:
                return []

        active_keywords: list[str] | tuple[str, ...] = []
        if target_mode in ("buysell", "folder_buysell"):
            active_keywords = DEFAULT_BUYSELL_KEYWORDS
        elif target_mode == "keywords":
            active_keywords = keywords or list(DEFAULT_BUYSELL_KEYWORDS)

        matched: list[dict[str, Any]] = []
        seen_ids: set[int] = set()

        async for dialog in client.get_dialogs():
            chat = getattr(dialog, "chat", None)
            if chat is None:
                continue
            if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
                continue

            cid = int(chat.id)
            if cid in seen_ids:
                continue

            if selected_folder is not None:
                in_folder = cid in selected_folder["include_ids"] or (
                    selected_folder["include_all_groups"]
                    and cid not in selected_folder["exclude_ids"]
                )
                if not in_folder:
                    continue

            title = (chat.title or "Untitled Group").strip()
            username = getattr(chat, "username", None)

            if active_keywords and not _matches_group_keywords(title, username, active_keywords):
                continue

            seen_ids.add(cid)
            matched.append(
                {
                    "chat_id": cid,
                    "title": title,
                    "username": username,
                    "is_private": not bool(username),
                }
            )

            if max_groups > 0 and len(matched) >= max_groups:
                break

        return matched

    async def _send_campaign_message(
        self,
        client: Client,
        telegram_user_id: int,
        chat_id: int,
        template: dict[str, Any],
    ) -> tuple[bool, str | None]:
        """Send a campaign template to a target group with per-account pacing and flood handling."""
        lock = self._account_send_locks.setdefault(telegram_user_id, asyncio.Lock())
        text = template.get("text", "")
        entities = deserialize_entities(template.get("entities_json"))

        async with lock:
            for attempt in range(2):
                try:
                    await client.send_message(
                        chat_id=chat_id,
                        text=text,
                        entities=entities or None,
                        parse_mode=ParseMode.DISABLED,
                    )
                    await asyncio.sleep(ACCOUNT_SEND_PACE_SECONDS)
                    return True, None
                except (FloodWait, FloodPremiumWait) as exc:
                    wait_sec = int(getattr(exc, "value", 10))
                    if attempt == 0 and wait_sec <= 120:
                        logger.warning(
                            "[CAMPAIGN] FloodWait (%ss) on chat=%s (user=%s); sleeping and retrying once.",
                            wait_sec,
                            chat_id,
                            telegram_user_id,
                        )
                        await asyncio.sleep(wait_sec + 1)
                        continue
                    return False, f"FloodWait({wait_sec}s)"
                except DEAD_SESSION_ERRORS:
                    raise
                except SlowmodeWait as exc:
                    return False, f"SlowmodeWait({getattr(exc, 'value', '?')}s)"
                except ChatWriteForbidden:
                    return False, "ChatWriteForbidden"
                except RPCError as exc:
                    return False, f"RPCError({type(exc).__name__})"
                except Exception as exc:
                    return False, str(exc)
        return False, "UnknownError"

    def _spawn_campaign_task(self, campaign_id: str, telegram_user_id: int) -> None:
        """Start an independent background asyncio.Task for a campaign (supports multi-campaign)."""
        norm_id = campaign_id.strip().upper()
        existing = self._campaign_tasks.get(norm_id)
        if existing is not None and not existing[1].done():
            return

        task = asyncio.create_task(
            self._run_campaign_loop(norm_id, telegram_user_id),
            name=f"campaign_{norm_id}",
        )
        self._campaign_tasks[norm_id] = (telegram_user_id, task)

    async def _cancel_campaign_task(self, campaign_id: str) -> None:
        norm_id = campaign_id.strip().upper()
        entry = self._campaign_tasks.pop(norm_id, None)
        if entry is not None and not entry[1].done():
            entry[1].cancel()
            try:
                await entry[1]
            except (asyncio.CancelledError, Exception):
                pass

    async def reload_campaigns(self) -> None:
        """Auto-resume all campaigns with status='running' on server startup."""
        try:
            running = await self.db.list_campaigns(status_filter="running")
        except Exception as exc:
            logger.warning(
                "[CAMPAIGN] Could not load campaigns table (run SQL migration if not created yet): %s",
                exc,
            )
            return

        resumed = 0
        for row in running:
            uid = int(row["telegram_user_id"])
            if uid not in self.active_clients:
                continue
            self._spawn_campaign_task(row["id"], uid)
            resumed += 1
        logger.info("Resumed %d running campaign(s) from Supabase.", resumed)

    async def _run_campaign_loop(self, campaign_id: str, telegram_user_id: int) -> None:
        """Execute campaign rounds until paused, blocked, deleted, or completed."""
        logger.info("[CAMPAIGN] Loop started for %s (user=%s)", campaign_id, telegram_user_id)
        try:
            while True:
                client = self.active_clients.get(telegram_user_id)
                if client is None:
                    logger.warning(
                        "[CAMPAIGN] Stopping loop %s: client for user=%s is offline.",
                        campaign_id,
                        telegram_user_id,
                    )
                    return

                cmp = await self.db.get_campaign(campaign_id, telegram_user_id)
                if not cmp or cmp.get("status") != "running":
                    return

                if not await self._check_account_entitlement(telegram_user_id, feature="campaigns"):
                    logger.info(
                        "[CAMPAIGN] Stopping %s for user=%s: plan expired.",
                        campaign_id,
                        telegram_user_id,
                    )
                    await self.db.update_campaign(
                        campaign_id, {"status": "paused"}, telegram_user_id
                    )
                    return

                template = await self._get_template_cached(
                    telegram_user_id, cmp.get("template_id")
                )
                if not template:
                    await self.db.update_campaign(
                        campaign_id, {"status": "paused"}, telegram_user_id
                    )
                    await client.send_message(
                        chat_id="me",
                        text=(
                            f"Campaign {campaign_id} paused automatically: "
                            f"template {cmp.get('template_id')} not found."
                        ),
                        parse_mode=ParseMode.DISABLED,
                    )
                    return

                groups: list[dict[str, Any]] = list(cmp.get("target_groups") or [])
                if not groups:
                    await self.db.update_campaign(
                        campaign_id, {"status": "paused"}, telegram_user_id
                    )
                    await client.send_message(
                        chat_id="me",
                        text=(
                            f"Campaign {campaign_id} paused: no target groups matched. "
                            f"Run /campaign_rescan {campaign_id} to refresh."
                        ),
                        parse_mode=ParseMode.DISABLED,
                    )
                    return

                delay_sec = max(MIN_CAMPAIGN_DELAY_SECONDS, int(cmp.get("delay_seconds", 15)))
                repeat_min = max(0, int(cmp.get("repeat_interval_minutes", 0)))
                round_sent = 0
                round_failed = 0
                total_sent = int(cmp.get("total_sent", 0))
                total_failed = int(cmp.get("total_failed", 0))

                for idx, grp in enumerate(groups):
                    # Re-check DB status and plan expiry before every single message
                    latest = await self.db.get_campaign(campaign_id, telegram_user_id)
                    if not latest or latest.get("status") != "running":
                        return
                    if not await self._check_account_entitlement(telegram_user_id, feature="campaigns"):
                        logger.info(
                            "[CAMPAIGN] Mid-round hard-stop %s for user=%s: plan expired.",
                            campaign_id,
                            telegram_user_id,
                        )
                        await self.db.update_campaign(
                            campaign_id, {"status": "paused"}, telegram_user_id
                        )
                        return

                    chat_id = int(grp["chat_id"])
                    ok, err = await self._send_campaign_message(
                        client, telegram_user_id, chat_id, template
                    )
                    if ok:
                        round_sent += 1
                        total_sent += 1
                    else:
                        round_failed += 1
                        total_failed += 1
                        logger.debug(
                            "[CAMPAIGN] %s failed chat=%s (%s): %s",
                            campaign_id,
                            chat_id,
                            grp.get("title"),
                            err,
                        )

                    # Sleep delay between groups (skip after last group in round)
                    if idx < len(groups) - 1:
                        await asyncio.sleep(delay_sec)

                now_iso = datetime.now(timezone.utc).isoformat()
                next_status = "running" if repeat_min > 0 else "completed"
                await self.db.update_campaign(
                    campaign_id,
                    {
                        "total_sent": total_sent,
                        "total_failed": total_failed,
                        "last_run_at": now_iso,
                        "status": next_status,
                    },
                    telegram_user_id,
                )

                summary_tail = (
                    f"Next round in {repeat_min} min."
                    if repeat_min > 0
                    else "Campaign completed (one-time run)."
                )
                try:
                    await client.send_message(
                        chat_id="me",
                        text=(
                            f"Campaign {campaign_id} ({cmp['name']}) round finished!\n"
                            f"Sent: {round_sent} | Failed: {round_failed} | Total Sent: {total_sent}\n"
                            f"{summary_tail}"
                        ),
                        parse_mode=ParseMode.DISABLED,
                    )
                except Exception:
                    pass

                if repeat_min <= 0:
                    return

                await asyncio.sleep(repeat_min * 60)
        except asyncio.CancelledError:
            logger.info("[CAMPAIGN] Loop cancelled for %s", campaign_id)
            raise
        except DEAD_SESSION_ERRORS as exc:
            logger.warning(
                "[CAMPAIGN] Dead session during %s for user=%s (%s); revoking cleanly.",
                campaign_id,
                telegram_user_id,
                type(exc).__name__,
            )
            await self.handle_session_revoked(
                telegram_user_id,
                f"Campaign {campaign_id}: {type(exc).__name__}",
            )
        except Exception as exc:
            logger.exception("[CAMPAIGN] Unhandled error in loop %s: %s", campaign_id, exc)
            try:
                await self.db.update_campaign(
                    campaign_id, {"status": "paused"}, telegram_user_id
                )
            except Exception:
                pass
        finally:
            current = self._campaign_tasks.get(campaign_id)
            if current is not None and current[1] is asyncio.current_task():
                self._campaign_tasks.pop(campaign_id, None)

    # -- Interactive Campaign Creation Wizard --

    async def _cmd_new_campaign(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        templates = await self.db.list_templates(telegram_user_id)
        if not templates:
            await message.reply_text(
                "You need at least one saved template before creating a campaign.\n"
                "Create one first with: /new <your message with Premium Custom Emojis>",
                parse_mode=ParseMode.DISABLED,
            )
            return

        self._campaign_wizards[telegram_user_id] = {
            "step": "name",
            "data": {},
        }
        await message.reply_text(
            "Campaign Creation Wizard (send /cancel anytime)\n"
            "===============================================\n\n"
            "Step 1/6 — Enter a name for this campaign\n"
            "(Example: BuySell Promo 1)",
            parse_mode=ParseMode.DISABLED,
        )

    async def _handle_campaign_wizard_step(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        wiz = self._campaign_wizards.get(telegram_user_id)
        if not wiz:
            return

        answer = (message.text or "").strip()
        step = wiz["step"]
        data: dict[str, Any] = wiz["data"]

        if step == "name":
            if len(answer) < 2 or len(answer) > 60:
                await message.reply_text(
                    "Campaign name must be 2–60 characters. Please try again:",
                    parse_mode=ParseMode.DISABLED,
                )
                return
            data["name"] = answer
            wiz["step"] = "template_id"

            templates = await self.db.list_templates(telegram_user_id)
            lines = ["Step 2/6 — Send the Template ID to broadcast:\n"]
            for tpl in templates[:10]:
                emoji_cnt = count_custom_emojis(tpl.get("entities_json"))
                preview = tpl["text"].replace("\n", " ")[:40]
                lines.append(f"• {tpl['id']} (Emojis: {emoji_cnt}) — {preview}")
            await message.reply_text("\n".join(lines), parse_mode=ParseMode.DISABLED)
            return

        if step == "template_id":
            tpl_id = answer.upper()
            tpl = await self._get_template_cached(telegram_user_id, tpl_id)
            if not tpl:
                await message.reply_text(
                    f"Template '{tpl_id}' not found. Send a valid Template ID (e.g. TPL-4F9A2B):",
                    parse_mode=ParseMode.DISABLED,
                )
                return
            data["template_id"] = tpl["id"]
            wiz["step"] = "target_mode"

            folders = await self._get_telegram_folders(client)
            wiz["folders"] = folders
            folder_hint = (
                ", ".join(f'"{f["title"]}"' for f in folders)
                if folders
                else "None detected"
            )
            await message.reply_text(
                "Step 3/6 — Choose how to detect target groups (reply 1, 2, 3, or 4):\n\n"
                "1 — Buy & Sell groups (auto-detect public & private groups with English buy/sell keywords)\n"
                "2 — Specific Telegram Folder\n"
                "3 — Custom group-name keywords\n"
                "4 — Specific Telegram Folder + Buy & Sell keyword filter\n\n"
                f"Your Telegram Folders: {folder_hint}",
                parse_mode=ParseMode.DISABLED,
            )
            return

        if step == "target_mode":
            mode_map = {
                "1": "buysell",
                "2": "folder",
                "3": "keywords",
                "4": "folder_buysell",
            }
            chosen = mode_map.get(answer)
            if not chosen:
                await message.reply_text(
                    "Please reply with 1, 2, 3, or 4:", parse_mode=ParseMode.DISABLED
                )
                return

            data["target_mode"] = chosen
            data["folder_name"] = None
            data["keywords"] = []

            if chosen in ("folder", "folder_buysell"):
                folders = wiz.get("folders") or await self._get_telegram_folders(client)
                wiz["folders"] = folders
                if not folders:
                    await message.reply_text(
                        "No Telegram Folders found on this account. Please pick 1 (Buy & Sell) or 3 (Custom keywords):",
                        parse_mode=ParseMode.DISABLED,
                    )
                    return
                wiz["step"] = "folder_name"
                lines = ["Step 3b — Reply with the folder number or exact folder name:\n"]
                for i, f in enumerate(folders, 1):
                    lines.append(f"{i}. {f['title']}")
                await message.reply_text("\n".join(lines), parse_mode=ParseMode.DISABLED)
                return

            if chosen == "keywords":
                wiz["step"] = "keywords"
                await message.reply_text(
                    "Step 3b — Send comma-separated English keywords to match group names\n"
                    "(Example: buy, sell, crypto, market, shop):",
                    parse_mode=ParseMode.DISABLED,
                )
                return

            wiz["step"] = "max_groups"
            await message.reply_text(
                "Step 4/6 — Max number of groups for this campaign?\n"
                "Send a number (e.g. 20), or 0 for all matched groups:",
                parse_mode=ParseMode.DISABLED,
            )
            return

        if step == "folder_name":
            folders = wiz.get("folders") or []
            selected_title: str | None = None
            if answer.isdigit():
                idx = int(answer) - 1
                if 0 <= idx < len(folders):
                    selected_title = folders[idx]["title"]
            else:
                for f in folders:
                    if f["title"].lower() == answer.lower():
                        selected_title = f["title"]
                        break

            if not selected_title:
                await message.reply_text(
                    "Folder not found. Reply with a valid folder number or exact name:",
                    parse_mode=ParseMode.DISABLED,
                )
                return

            data["folder_name"] = selected_title
            wiz["step"] = "max_groups"
            await message.reply_text(
                f"Selected folder: {selected_title}\n\n"
                "Step 4/6 — Max number of groups for this campaign?\n"
                "Send a number (e.g. 20), or 0 for all matched groups:",
                parse_mode=ParseMode.DISABLED,
            )
            return

        if step == "keywords":
            kws = [k.strip().lower() for k in answer.split(",") if k.strip()]
            if not kws:
                await message.reply_text(
                    "Please enter at least one keyword (comma-separated):",
                    parse_mode=ParseMode.DISABLED,
                )
                return
            data["keywords"] = kws
            wiz["step"] = "max_groups"
            await message.reply_text(
                f"Keywords set: {', '.join(kws)}\n\n"
                "Step 4/6 — Max number of groups for this campaign?\n"
                "Send a number (e.g. 20), or 0 for all matched groups:",
                parse_mode=ParseMode.DISABLED,
            )
            return

        if step == "max_groups":
            try:
                max_g = int(answer)
                if max_g < 0:
                    raise ValueError
            except ValueError:
                await message.reply_text(
                    "Please enter a whole number >= 0 (0 = unlimited):",
                    parse_mode=ParseMode.DISABLED,
                )
                return
            data["max_groups"] = max_g
            wiz["step"] = "delay_seconds"
            await message.reply_text(
                f"Step 5/6 — Delay between each group in seconds?\n"
                f"(Minimum {MIN_CAMPAIGN_DELAY_SECONDS}s, recommended 15–30s to prevent FloodWait):",
                parse_mode=ParseMode.DISABLED,
            )
            return

        if step == "delay_seconds":
            try:
                delay_s = int(answer)
                if delay_s < MIN_CAMPAIGN_DELAY_SECONDS or delay_s > MAX_CAMPAIGN_DELAY_SECONDS:
                    raise ValueError
            except ValueError:
                await message.reply_text(
                    f"Please enter a number between {MIN_CAMPAIGN_DELAY_SECONDS} and {MAX_CAMPAIGN_DELAY_SECONDS} seconds:",
                    parse_mode=ParseMode.DISABLED,
                )
                return
            data["delay_seconds"] = delay_s
            wiz["step"] = "repeat_interval_minutes"
            await message.reply_text(
                "Step 6/6 — Repeat interval in minutes between full rounds?\n"
                "(Example: 60 to repeat every hour, or 0 for a one-time campaign):",
                parse_mode=ParseMode.DISABLED,
            )
            return

        if step == "repeat_interval_minutes":
            try:
                repeat_m = int(answer)
                if repeat_m < 0:
                    raise ValueError
            except ValueError:
                await message.reply_text(
                    "Please enter a whole number >= 0 (minutes):",
                    parse_mode=ParseMode.DISABLED,
                )
                return

            data["repeat_interval_minutes"] = repeat_m
            self._campaign_wizards.pop(telegram_user_id, None)

            await message.reply_text(
                "Scanning your public & private groups now...",
                parse_mode=ParseMode.DISABLED,
            )
            matched_groups = await self._discover_groups(
                client=client,
                target_mode=data["target_mode"],
                folder_name=data.get("folder_name"),
                keywords=data.get("keywords"),
                max_groups=data["max_groups"],
            )

            cmp = await self.db.create_campaign(
                telegram_user_id=telegram_user_id,
                name=data["name"],
                template_id=data["template_id"],
                target_mode=data["target_mode"],
                folder_name=data.get("folder_name"),
                keywords=data.get("keywords") or [],
                max_groups=data["max_groups"],
                delay_seconds=data["delay_seconds"],
                repeat_interval_minutes=data["repeat_interval_minutes"],
                target_groups=matched_groups,
            )

            pub_cnt = sum(1 for g in matched_groups if not g.get("is_private"))
            priv_cnt = sum(1 for g in matched_groups if g.get("is_private"))
            sample_lines = []
            for g in matched_groups[:8]:
                tag = f"@{g['username']}" if g.get("username") else "Private"
                sample_lines.append(f"  • {g['title']} ({tag}) [{g['chat_id']}]")
            if len(matched_groups) > 8:
                sample_lines.append(f"  ...and {len(matched_groups) - 8} more")

            samples_block = "\n".join(sample_lines) if sample_lines else "  (No matching groups found)"
            repeat_label = (
                f"Every {cmp['repeat_interval_minutes']} min"
                if cmp["repeat_interval_minutes"] > 0
                else "One-time"
            )

            await message.reply_text(
                f"Campaign Created!\n"
                f"=================\n"
                f"ID: {cmp['id']}\n"
                f"Name: {cmp['name']}\n"
                f"Template: {cmp['template_id']}\n"
                f"Mode: {cmp['target_mode']}"
                + (f" (Folder: {cmp['folder_name']})" if cmp.get("folder_name") else "")
                + f"\nMatched Groups: {len(matched_groups)} (Public: {pub_cnt}, Private: {priv_cnt})\n"
                f"Delay: {cmp['delay_seconds']}s per group | Repeat: {repeat_label}\n\n"
                f"Groups:\n{samples_block}\n\n"
                f"Launch now with:\n/campaign_start {cmp['id']}",
                parse_mode=ParseMode.DISABLED,
            )

    # -- Campaign Management Commands --

    async def _cmd_list_campaigns(
        self, message: Message, telegram_user_id: int
    ) -> None:
        rows = await self.db.list_campaigns(telegram_user_id=telegram_user_id)
        if not rows:
            await message.reply_text(
                "No campaigns yet. Use /new_campaign to create one.",
                parse_mode=ParseMode.DISABLED,
            )
            return

        lines = [f"Your Campaigns ({len(rows)}):"]
        for c in rows:
            g_cnt = len(c.get("target_groups") or [])
            rep = (
                f"{c['repeat_interval_minutes']}m"
                if c.get("repeat_interval_minutes", 0) > 0
                else "once"
            )
            lines.append(
                f"• {c['id']} [{str(c['status']).upper()}] — {c['name']}\n"
                f"  Tpl: {c['template_id']} | Groups: {g_cnt} | Delay: {c['delay_seconds']}s | Repeat: {rep}\n"
                f"  Sent: {c.get('total_sent', 0)} | Failed: {c.get('total_failed', 0)}"
            )
        await message.reply_text("\n".join(lines), parse_mode=ParseMode.DISABLED)

    async def _cmd_campaign_start(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /campaign_start <CMP_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        cmp_id = parts[1].strip().upper()
        cmp = await self.db.get_campaign(cmp_id, telegram_user_id)
        if not cmp:
            await message.reply_text(
                f"Campaign {cmp_id} not found.", parse_mode=ParseMode.DISABLED
            )
            return

        if cmp.get("status") == "blocked":
            await message.reply_text(
                f"Campaign {cmp_id} is BLOCKED. Unblock it first with /campaign_unblock {cmp_id}.",
                parse_mode=ParseMode.DISABLED,
            )
            return

        groups = cmp.get("target_groups") or []
        if not groups:
            await message.reply_text(
                f"Campaign {cmp_id} has 0 matched groups. Run /campaign_rescan {cmp_id} first.",
                parse_mode=ParseMode.DISABLED,
            )
            return

        await self.db.update_campaign(cmp_id, {"status": "running"}, telegram_user_id)
        self._spawn_campaign_task(cmp_id, telegram_user_id)
        await message.reply_text(
            f"Campaign {cmp_id} ({cmp['name']}) LAUNCHED!\n"
            f"Broadcasting {cmp['template_id']} to {len(groups)} group(s) "
            f"with {cmp['delay_seconds']}s delay.",
            parse_mode=ParseMode.DISABLED,
        )

    async def _cmd_campaign_pause(
        self, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /campaign_pause <CMP_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        cmp_id = parts[1].strip().upper()
        cmp = await self.db.get_campaign(cmp_id, telegram_user_id)
        if not cmp:
            await message.reply_text(
                f"Campaign {cmp_id} not found.", parse_mode=ParseMode.DISABLED
            )
            return

        await self.db.update_campaign(cmp_id, {"status": "paused"}, telegram_user_id)
        await self._cancel_campaign_task(cmp_id)
        await message.reply_text(
            f"Campaign {cmp_id} PAUSED.", parse_mode=ParseMode.DISABLED
        )

    async def _cmd_campaign_block(
        self, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /campaign_block <CMP_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        cmp_id = parts[1].strip().upper()
        cmp = await self.db.get_campaign(cmp_id, telegram_user_id)
        if not cmp:
            await message.reply_text(
                f"Campaign {cmp_id} not found.", parse_mode=ParseMode.DISABLED
            )
            return

        await self.db.update_campaign(cmp_id, {"status": "blocked"}, telegram_user_id)
        await self._cancel_campaign_task(cmp_id)
        await message.reply_text(
            f"Campaign {cmp_id} STOPPED & BLOCKED.\n"
            f"Use /campaign_unblock {cmp_id} to allow launching again.",
            parse_mode=ParseMode.DISABLED,
        )

    async def _cmd_campaign_unblock(
        self, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /campaign_unblock <CMP_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        cmp_id = parts[1].strip().upper()
        cmp = await self.db.get_campaign(cmp_id, telegram_user_id)
        if not cmp:
            await message.reply_text(
                f"Campaign {cmp_id} not found.", parse_mode=ParseMode.DISABLED
            )
            return

        await self.db.update_campaign(cmp_id, {"status": "paused"}, telegram_user_id)
        await message.reply_text(
            f"Campaign {cmp_id} UNBLOCKED (status: paused).\n"
            f"Launch with /campaign_start {cmp_id}.",
            parse_mode=ParseMode.DISABLED,
        )

    async def _cmd_campaign_groups(
        self, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /campaign_groups <CMP_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        cmp_id = parts[1].strip().upper()
        cmp = await self.db.get_campaign(cmp_id, telegram_user_id)
        if not cmp:
            await message.reply_text(
                f"Campaign {cmp_id} not found.", parse_mode=ParseMode.DISABLED
            )
            return

        groups = cmp.get("target_groups") or []
        if not groups:
            await message.reply_text(
                f"Campaign {cmp_id} has 0 matched groups.", parse_mode=ParseMode.DISABLED
            )
            return

        lines = [f"Matched Groups for {cmp_id} ({len(groups)}):"]
        for i, g in enumerate(groups[:40], 1):
            tag = f"@{g['username']}" if g.get("username") else "Private"
            lines.append(f"{i}. {g['title']} ({tag}) | {g['chat_id']}")
        if len(groups) > 40:
            lines.append(f"...and {len(groups) - 40} more groups.")
        await message.reply_text("\n".join(lines), parse_mode=ParseMode.DISABLED)

    async def _cmd_campaign_rescan(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /campaign_rescan <CMP_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        cmp_id = parts[1].strip().upper()
        cmp = await self.db.get_campaign(cmp_id, telegram_user_id)
        if not cmp:
            await message.reply_text(
                f"Campaign {cmp_id} not found.", parse_mode=ParseMode.DISABLED
            )
            return

        await message.reply_text(
            f"Rescanning groups for {cmp_id}...", parse_mode=ParseMode.DISABLED
        )
        matched = await self._discover_groups(
            client=client,
            target_mode=cmp["target_mode"],
            folder_name=cmp.get("folder_name"),
            keywords=cmp.get("keywords"),
            max_groups=int(cmp.get("max_groups", 0)),
        )
        await self.db.update_campaign(
            cmp_id, {"target_groups": matched}, telegram_user_id
        )
        pub_cnt = sum(1 for g in matched if not g.get("is_private"))
        priv_cnt = sum(1 for g in matched if g.get("is_private"))
        await message.reply_text(
            f"Rescan complete for {cmp_id}!\n"
            f"Matched Groups: {len(matched)} (Public: {pub_cnt}, Private: {priv_cnt})",
            parse_mode=ParseMode.DISABLED,
        )

    async def _cmd_campaign_del(
        self, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text(
                "Usage: /campaign_del <CMP_ID>", parse_mode=ParseMode.DISABLED
            )
            return

        cmp_id = parts[1].strip().upper()
        await self._cancel_campaign_task(cmp_id)
        deleted = await self.db.delete_campaign(cmp_id, telegram_user_id)
        if deleted:
            await message.reply_text(
                f"Stopped and deleted campaign {cmp_id}.", parse_mode=ParseMode.DISABLED
            )
        else:
            await message.reply_text(
                f"Campaign {cmp_id} not found.", parse_mode=ParseMode.DISABLED
            )

    async def _cmd_scan_groups(
        self, client: Client, message: Message, telegram_user_id: int
    ) -> None:
        parts = (message.text or "").split(maxsplit=1)
        custom_kws = (
            [k.strip().lower() for k in parts[1].split(",") if k.strip()]
            if len(parts) > 1 and parts[1].strip()
            else None
        )
        target_mode = "keywords" if custom_kws else "buysell"

        await message.reply_text(
            "Scanning your Buy/Sell groups & Telegram folders...",
            parse_mode=ParseMode.DISABLED,
        )
        folders = await self._get_telegram_folders(client)
        matched = await self._discover_groups(
            client=client,
            target_mode=target_mode,
            keywords=custom_kws,
            max_groups=0,
        )

        pub_cnt = sum(1 for g in matched if not g.get("is_private"))
        priv_cnt = sum(1 for g in matched if g.get("is_private"))
        folder_names = ", ".join(f["title"] for f in folders) if folders else "None"

        lines = [
            f"Group Scan Results ({'Custom Keywords' if custom_kws else 'Buy & Sell Detector'})",
            "================================================",
            f"Telegram Folders: {folder_names}",
            f"Matched Groups: {len(matched)} (Public: {pub_cnt}, Private: {priv_cnt})\n",
        ]
        for i, g in enumerate(matched[:35], 1):
            tag = f"@{g['username']}" if g.get("username") else "Private"
            lines.append(f"{i}. {g['title']} ({tag}) | {g['chat_id']}")
        if len(matched) > 35:
            lines.append(f"...and {len(matched) - 35} more groups.")
        lines.append("\nStart a campaign anytime with /new_campaign")

        await message.reply_text("\n".join(lines), parse_mode=ParseMode.DISABLED)

