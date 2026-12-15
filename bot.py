from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

# Ensure an event loop exists before importing ftmgram / kurigram on Python 3.14+
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ftmgram import Client as BotClient
from ftmgram import filters as bot_filters
from ftmgram import raw as bot_raw
from ftmgram.enums import ParseMode as BotParseMode
from ftmgram.handlers import CallbackQueryHandler
from ftmgram.handlers import MessageHandler as BotMessageHandler
from ftmgram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message as BotMessage,
    MessageEntity,
    WebAppInfo,
)

# Kurigram is used strictly for temporary userbot auth/validation clients
from pyrogram import Client as UserClient
from pyrogram.errors import (
    BadRequest,
    FloodPremiumWait,
    FloodWait,
    PasswordHashInvalid,
    PhoneCodeEmpty,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    PhoneNumberBanned,
    PhoneNumberFlood,
    PhoneNumberInvalid,
    RPCError,
    SessionPasswordNeeded,
)

from urllib.parse import quote

from config import (
    ADMIN_USER_IDS,
    FREE_TRIAL_DAYS,
    REFERRAL_REWARD_DAYS,
    REFERRAL_REWARD_PLAN,
    REFERRALS_REQUIRED,
    get_configured_payment_methods,
    get_force_join_info,
    get_mini_app_url,
    get_payment_method,
    get_plan_config,
)
from emojis import (
    BUTTON_CUSTOM_EMOJI_SUPPORTED,
    BUTTON_STYLE_SUPPORTED,
    RichText,
    deserialize_to_ftmgram_entities,
    make_button,
    render_ui_message,
    serialize_bot_entities,
    utf16_len,
)
from entitlements import (
    build_progress_bar,
    claim_free_trial,
    get_user_entitlement,
    grant_or_extend_plan,
    process_referral_milestone,
)
from redis_cache import RedisCache
from userbot import (
    CLIENT_APP_VERSION,
    CLIENT_DEVICE_MODEL,
    CLIENT_SLEEP_THRESHOLD,
    CLIENT_SYSTEM_VERSION,
    DEFAULT_OFFLINE_COOLDOWN_SECONDS,
    MAX_CAMPAIGN_DELAY_SECONDS,
    MAX_OFFLINE_COOLDOWN_SECONDS,
    MIN_CAMPAIGN_DELAY_SECONDS,
    MIN_OFFLINE_COOLDOWN_SECONDS,
    TEMPLATE_ID_RE,
    SupabaseStore,
    UserbotManager,
    count_custom_emojis,
    extract_custom_emoji_ids,
)

logger = logging.getLogger("nexapilot.bot")

BOT_AUTH_TTL_SECONDS = 600.0  # 10 minutes


# ---------------------------------------------------------------------------
# NexaPilot Multi-User Bot Controller (ftmgram + Redis Fast-UI Cache)
# ---------------------------------------------------------------------------


class NexaPilotBot:
    """Multi-user inline control panel for NexaPilot using ftmgram and Redis cache."""

    def __init__(
        self,
        bot_token: str,
        api_id: int,
        api_hash: str,
        db: SupabaseStore,
        manager: UserbotManager,
        cache: RedisCache | None = None,
        agent_engine: Any = None,
        escrow_service: Any = None,
        moderation_service: Any = None,
    ) -> None:
        self.bot_token = bot_token
        self.api_id = api_id
        self.api_hash = api_hash
        self.db = db
        self.manager = manager
        self.cache = cache if cache is not None else RedisCache("")
        self.agent_engine = agent_engine
        self.escrow_service = escrow_service
        self.moderation_service = moderation_service
        self._escrow_cmd_router: Any = None
        self._escrow_ai_coordinator: Any = None
        self._context_detector: Any = None
        self._group_agent: Any = None
        self._admin_notifier: Any = None
        self._group_recent_msgs: dict[int, list[dict[str, Any]]] = {}
        self._group_member_cache: dict[tuple[int, str], dict[str, Any]] = {}
        if escrow_service is not None and moderation_service is not None:
            from admin_notifications import AdminNotificationService
            from context_detector import ContextAwareDetector
            from escrow_ai_coordinator import EscrowAICoordinator
            from escrow_commands import EscrowSlashCommandRouter
            from group_agent_brain import PerGroupSmartAgent

            self._admin_notifier = AdminNotificationService(
                dm_sender=self._send_admin_dm,
                store=escrow_service.store,
            )
            self._escrow_ai_coordinator = EscrowAICoordinator(
                escrow_service=escrow_service,
                moderation_service=moderation_service,
                proxy_pool=getattr(agent_engine, "proxy_pool", None),
                member_resolver=self._resolve_group_username,
            )
            self._escrow_cmd_router = EscrowSlashCommandRouter(
                escrow_service=escrow_service,
                moderation_service=moderation_service,
                ai_coordinator=self._escrow_ai_coordinator,
            )
            self._context_detector = ContextAwareDetector(store=escrow_service.store)
            self._group_agent = PerGroupSmartAgent(
                escrow_service=escrow_service,
                moderation_service=moderation_service,
                proxy_pool=getattr(agent_engine, "proxy_pool", None),
                admin_fetcher=self._fetch_telegram_group_admins,
                member_resolver=self._resolve_group_username,
                notifier=self._admin_notifier,
            )

        self.client = BotClient(
            name="nexapilot_bot",
            api_id=self.api_id,
            api_hash=self.api_hash,
            bot_token=self.bot_token,
            in_memory=True,
        )

        # Per-owner temporary Kurigram login client: owner_user_id -> dict
        self._pending_logins: dict[int, dict[str, Any]] = {}
        self.bot_username: str = ""
        self.bot_user_id: int | None = None
        self.is_running: bool = False

    async def start(self) -> None:
        async def _on_start(c: BotClient, m: BotMessage) -> None:
            await self._handle_start(c, m)

        async def _on_text(c: BotClient, m: BotMessage) -> None:
            await self._handle_private_text(c, m)

        async def _on_group_msg(_c: BotClient, m: BotMessage) -> None:
            await self._handle_group_moderation_message(m)

        async def _on_callback(c: BotClient, cq: CallbackQuery) -> None:
            await self._handle_callback(c, cq)

        self.client.add_handler(
            BotMessageHandler(
                _on_start,
                bot_filters.private & bot_filters.command(["start", "menu", "help"]),
            ),
            group=0,
        )
        self.client.add_handler(
            BotMessageHandler(
                _on_text,
                bot_filters.private
                & (bot_filters.text | bot_filters.photo | bot_filters.document)
                & ~bot_filters.command(["start", "menu", "help"]),
            ),
            group=1,
        )
        self.client.add_handler(
            BotMessageHandler(_on_group_msg, bot_filters.group),
            group=2,
        )
        self.client.add_handler(CallbackQueryHandler(_on_callback), group=0)

        await self.client.start()
        self.is_running = True
        me = await self.client.get_me()
        self.bot_username = str(getattr(me, "username", "") or "")
        self.bot_user_id = int(getattr(me, "id", 0) or 0) or None
        if self._group_agent is not None:
            if self.bot_username:
                self._group_agent.bot_username = self.bot_username.lstrip("@")
            if self.bot_user_id:
                self._group_agent.bot_user_id = self.bot_user_id
        if self._admin_notifier is not None and self.bot_username:
            self._admin_notifier.bot_username = self.bot_username.lstrip("@")
        logger.info(
            "NexaPilot ftmgram Bot started as @%s (id=%s, button_emoji=%s, button_style=%s, redis=%s)",
            me.username,
            me.id,
            BUTTON_CUSTOM_EMOJI_SUPPORTED,
            BUTTON_STYLE_SUPPORTED,
            self.cache.is_connected,
        )

    async def stop(self) -> None:
        for owner_id in list(self._pending_logins.keys()):
            await self._cleanup_login(owner_id)
        if self.is_running:
            try:
                await self.client.stop()
            except Exception as exc:
                logger.warning("Error stopping NexaPilot bot: %s", exc)
            self.is_running = False
            logger.info("NexaPilot ftmgram Bot stopped.")

    async def cleanup_expired_logins(self) -> None:
        now = time.monotonic()
        for owner_id, entry in list(self._pending_logins.items()):
            if now - entry.get("created_at", 0.0) > BOT_AUTH_TTL_SECONDS:
                await self._cleanup_login(owner_id)

    async def _cleanup_login(self, owner_user_id: int) -> None:
        entry = self._pending_logins.pop(owner_user_id, None)
        if entry and entry.get("client") is not None:
            try:
                if getattr(entry["client"], "is_connected", False):
                    await entry["client"].disconnect()
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # Unified Premium Custom Emoji Send / Edit Engine (100% of Bot UI)
    # -----------------------------------------------------------------------

    async def _raw_edit_with_entities(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        entities: list[MessageEntity],
        markup: InlineKeyboardMarkup | None,
    ) -> None:
        """
        Raw messages.EditMessage fallback that guarantees CUSTOM_EMOJI entities
        AND inline button icons/styles survive edits in all ftmgram builds.
        Handles both synchronous and async InlineKeyboardMarkup.write().
        """
        peer = await self.client.resolve_peer(chat_id)
        raw_entities = []
        for ent in entities:
            cid = getattr(ent, "custom_emoji_id", None)
            if cid is not None:
                raw_entities.append(
                    bot_raw.types.MessageEntityCustomEmoji(
                        offset=int(ent.offset),
                        length=int(ent.length),
                        document_id=int(cid),
                    )
                )

        raw_markup = None
        if markup is not None:
            written = markup.write(self.client)
            raw_markup = await written if inspect.isawaitable(written) else written

        await self.client.invoke(
            bot_raw.functions.messages.EditMessage(
                peer=peer,
                id=message_id,
                message=text,
                entities=raw_entities or None,
                reply_markup=raw_markup,
            )
        )

    async def send_ui(
        self,
        chat_id: int,
        rich: RichText,
        markup: InlineKeyboardMarkup | None = None,
    ) -> BotMessage:
        """Unified sender: preserves Premium Custom Emojis in 100% of new bot messages."""
        text, entities = render_ui_message(rich)
        try:
            return await self.client.send_message(
                chat_id=chat_id,
                text=text,
                entities=entities or None,
                parse_mode=BotParseMode.DISABLED,
                reply_markup=markup,
            )
        except Exception as exc:
            logger.warning("send_ui entities mode failed (%s); trying HTML custom emoji mode.", exc)
            try:
                return await self.client.send_message(
                    chat_id=chat_id,
                    text=rich.build_html(),
                    parse_mode=BotParseMode.HTML,
                    reply_markup=markup,
                )
            except Exception as html_exc:
                logger.warning("send_ui HTML fallback failed (%s); sending plain text.", html_exc)
                return await self.client.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=BotParseMode.DISABLED,
                    reply_markup=markup,
                )

    async def edit_ui(
        self,
        cq: CallbackQuery,
        rich: RichText,
        markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        """
        Unified editor: invokes raw messages.EditMessage FIRST so ftmgram's
        high-level edit_message_text wrapper cannot silently strip CUSTOM_EMOJI
        entities, while preserving all button icons and color styles.
        """
        text, entities = render_ui_message(rich)
        chat_id = cq.message.chat.id
        msg_id = cq.message.id

        # 1. Primary: raw messages.EditMessage with explicit MessageEntityCustomEmoji
        try:
            await self._raw_edit_with_entities(chat_id, msg_id, text, entities, markup)
            return
        except Exception as raw_exc:
            if "MESSAGE_NOT_MODIFIED" in str(raw_exc).upper():
                return
            logger.warning("raw EditMessage failed (%s); trying HTML custom emoji edit.", raw_exc)

        # 2. Fallback: HTML <emoji id="...">...</emoji> edit
        try:
            await self.client.edit_message_text(
                chat_id=chat_id,
                message_id=msg_id,
                text=rich.build_html(),
                parse_mode=BotParseMode.HTML,
                reply_markup=markup,
            )
            return
        except Exception as html_exc:
            if "MESSAGE_NOT_MODIFIED" in str(html_exc).upper():
                return
            logger.warning("edit_ui HTML fallback failed (%s); trying entities edit.", html_exc)

        # 3. Last-resort high-level edit_message_text
        try:
            await self.client.edit_message_text(
                chat_id=chat_id,
                message_id=msg_id,
                text=text,
                entities=entities or None,
                parse_mode=BotParseMode.DISABLED,
                reply_markup=markup,
            )
        except Exception as plain_exc:
            if "MESSAGE_NOT_MODIFIED" not in str(plain_exc).upper():
                logger.warning("edit_ui final fallback failed: %s", plain_exc)

    # -----------------------------------------------------------------------
    # Cache-Aside Per-User Data Loaders (Strictly Scoped by owner_user_id)
    # -----------------------------------------------------------------------

    async def _ensure_bot_user(self, user: Any) -> dict[str, Any]:
        owner_id = int(user.id)
        cached = await self.cache.get_user_cache(owner_id, "profile")
        if cached and cached.get("bot_user"):
            return cached["bot_user"]
        bot_user = await self.db.upsert_bot_user(
            owner_user_id=owner_id,
            username=getattr(user, "username", None),
            first_name=getattr(user, "first_name", None),
        )
        accounts = await self.db.get_owner_accounts(owner_id)
        await self.cache.set_user_cache(
            owner_id, "profile", {"bot_user": bot_user, "accounts": accounts}
        )
        return bot_user

    async def _get_owner_profile(self, owner_user_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        cached = await self.cache.get_user_cache(owner_user_id, "profile")
        if cached and "bot_user" in cached and "accounts" in cached:
            return cached["bot_user"], cached["accounts"]
        bot_user = await self.db.get_bot_user(owner_user_id) or {"max_accounts": 1}
        accounts = await self.db.get_owner_accounts(owner_user_id)
        await self.cache.set_user_cache(
            owner_user_id, "profile", {"bot_user": bot_user, "accounts": accounts}
        )
        return bot_user, accounts

    async def _get_owned_account(self, owner_user_id: int) -> dict[str, Any] | None:
        _, accounts = await self._get_owner_profile(owner_user_id)
        return accounts[0] if accounts else None

    async def _get_cached_templates(self, owner_id: int, uid: int) -> list[dict[str, Any]]:
        cached = await self.cache.get_user_cache(owner_id, "templates")
        if isinstance(cached, list):
            return cached
        rows = await self.db.list_templates(uid)
        await self.cache.set_user_cache(owner_id, "templates", rows)
        return rows

    async def _get_cached_campaigns(self, owner_id: int, uid: int) -> list[dict[str, Any]]:
        cached = await self.cache.get_user_cache(owner_id, "campaigns")
        if isinstance(cached, list):
            return cached
        rows = await self.db.list_campaigns(uid)
        await self.cache.set_user_cache(owner_id, "campaigns", rows)
        return rows

    async def _get_cached_schedules(self, owner_id: int, uid: int) -> list[dict[str, Any]]:
        cached = await self.cache.get_user_cache(owner_id, "schedules")
        if isinstance(cached, list):
            return cached
        rows = await self.db.list_active_scheduled_posts(uid)
        await self.cache.set_user_cache(owner_id, "schedules", rows)
        return rows

    async def _get_cached_settings(self, owner_id: int, uid: int) -> dict[str, Any]:
        cached = await self.cache.get_user_cache(owner_id, "settings")
        if isinstance(cached, dict):
            return cached
        m_on, m_tpl = self.manager._mention_cache.get(uid, (False, None))
        w_on, w_tpl = self.manager._welcome_cache.get(uid, (False, None))
        o_on, o_mode, o_tpl, o_cd = self.manager._offline_cache.get(
            uid, (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS)
        )
        kws = await self.db.list_keyword_replies(uid)
        payload = {
            "mention_enabled": m_on,
            "mention_template_id": m_tpl,
            "welcome_enabled": w_on,
            "welcome_template_id": w_tpl,
            "offline_enabled": o_on,
            "offline_mode": o_mode,
            "offline_template_id": o_tpl,
            "offline_cooldown_seconds": o_cd,
            "keyword_replies": kws,
        }
        await self.cache.set_user_cache(owner_id, "settings", payload)
        return payload

    async def _require_account(
        self,
        owner_user_id: int,
        cq: CallbackQuery | None = None,
        chat_id: int | None = None,
    ) -> dict[str, Any] | None:
        acc = await self._get_owned_account(owner_user_id)
        if acc is not None:
            return acc
        r = RichText()
        r.line("No Connected Account", icon="warn")
        r.line("Connect your Telegram account first to use this feature.")
        kb = InlineKeyboardMarkup(
            [
                [make_button("Add Account", "np:acc", "connect_otp", style="success")],
                [make_button("Main Menu", "np:home", "home", style="primary")],
            ]
        )
        if cq is not None:
            await self.edit_ui(cq, r, kb)
        elif chat_id is not None:
            await self.send_ui(chat_id, r, kb)
        return None

    # -- Keyboards (Colored Buttons + Premium Custom Emoji Icons) --

    def _main_menu_kb(self, ent: dict[str, Any] | None = None) -> InlineKeyboardMarkup:
        can_auto = bool(ent.get("can_use_auto_replies")) if ent else True
        can_sched = bool(ent.get("can_use_schedules")) if ent else True
        is_active = bool(ent.get("is_active")) if ent else True

        auto_btn = make_button(
            "Auto-Replies" if can_auto else "Auto-Replies (Ultra)",
            "np:auto",
            "auto_replies" if can_auto else "locked",
            style="primary",
        )
        sched_btn = make_button(
            "Schedules" if can_sched else "Schedules (Pro)",
            "np:sched",
            "schedules" if can_sched else "locked",
            style="primary",
        )
        tpl_btn = make_button(
            "My Messages",
            "np:tpl",
            "templates" if is_active else "locked",
            style="primary",
        )
        cmp_btn = make_button(
            "Auto Post",
            "np:cmp",
            "campaigns" if is_active else "locked",
            style="primary",
        )

        rows: list[list[InlineKeyboardButton]] = []
        mini_url = get_mini_app_url()
        is_admin = bool(ent.get("is_admin")) if ent else False
        if mini_url:
            if is_admin:
                sep = "&" if "?" in mini_url else "?"
                admin_url = f"{mini_url}{sep}open=admin"
                rows.append(
                    [
                        make_button(
                            "Open NexaPilot App",
                            emoji_key="webapp",
                            style="primary",
                            web_app=WebAppInfo(url=mini_url),
                        ),
                        make_button(
                            "Admin Panel",
                            emoji_key="admin_panel",
                            style="primary",
                            web_app=WebAppInfo(url=admin_url),
                        ),
                    ]
                )
            else:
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
        # Bengali-first Buy-Sell Group Escrow & Control Panel Menu
        rows.extend(
            [
                [make_button("➕ আমাকে কেনাবেচা গ্রুপে যুক্ত করুন", "np:gp:add", "add", style="success")],
                [
                    make_button("🏠 আমার গ্রুপসমূহ", "np:gp:mygroups", "home", style="primary"),
                    make_button("💎 প্ল্যান ও ফি", "np:gp:plans", "premium", style="primary"),
                ],
                [
                    make_button("📊 হিসাব-নিকাশ", "np:gp:accounting", "stat", style="primary"),
                    make_button("🛡 Admin প্যানেল", "np:gp:adminpanel", "shield", style="primary"),
                ],
                [make_button("❓ সাহায্য / কিভাবে কাজ করে", "np:gp:help", "info", style="primary")],
            ]
        )
        rows.extend(
            [
                [
                    make_button("AI Agent", "np:agent", "ai_agent", style="success"),
                ],
                [
                    make_button("My Account", "np:acc", "my_account", style="primary"),
                    tpl_btn,
                ],
                [
                    cmp_btn,
                    auto_btn,
                ],
                [
                    sched_btn,
                    make_button("Status & Health", "np:status", "status_health", style="primary"),
                ],
                [
                    make_button("Upgrade / Plans", "np:plans", "upgrade", style="success"),
                    make_button("Refer & Earn", "np:ref", "referral", style="primary"),
                ],
                [
                    make_button("Refresh Dashboard", "np:home:refresh", "refresh", style="primary"),
                ],
            ]
        )
        return InlineKeyboardMarkup(rows)

    def _cancel_kb(self, back: str = "np:home") -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[make_button("Cancel", f"np:cancel:{back}", "cancel", style="danger")]]
        )

    # -- Force-Join, Trial & Feature Gate Helpers --

    async def _is_channel_member(self, user_id: int) -> bool:
        chat_ref, _ = get_force_join_info()
        if not chat_ref:
            return True
        try:
            member = await self.client.get_chat_member(chat_ref, user_id)
            status_name = str(getattr(getattr(member, "status", None), "name", "")).upper()
            return status_name in ("OWNER", "CREATOR", "ADMINISTRATOR", "MEMBER", "RESTRICTED")
        except Exception as exc:
            logger.debug("Channel membership check failed for user=%s (%s): %s", user_id, chat_ref, exc)
            return False

    def _build_force_join_screen(self, first_name: str | None = None) -> tuple[RichText, InlineKeyboardMarkup]:
        chat_ref, join_url = get_force_join_info()
        r = RichText()
        r.line("Welcome to NexaPilot!", icon="brand")
        r.line("========================")
        if first_name:
            r.line(f"Hello, {first_name}!", icon="spark")
        r.line(f"To unlock NexaPilot, please join our official channel first: {chat_ref}", icon="channel")
        r.line("After joining, tap 'Verify Membership' below to continue.", icon="ok")
        kb = InlineKeyboardMarkup(
            [
                [make_button("Join Channel", url=join_url, emoji_key="join_channel", style="primary")],
                [make_button("Verify Membership", "np:verify_join", "verify_join", style="success")],
            ]
        )
        return r, kb

    def _build_claim_trial_screen(self, first_name: str | None = None) -> tuple[RichText, InlineKeyboardMarkup]:
        trial_cfg = get_plan_config("trial")
        r = RichText()
        r.line(f"Claim Your {FREE_TRIAL_DAYS}-Day Free Trial", icon="trial")
        r.line("================================")
        if first_name:
            r.line(f"Welcome aboard, {first_name}!", icon="spark")
        r.line("Starter Access (Non-Premium Trial) includes:", icon="ok")
        r.line(f"• {trial_cfg['max_accounts']} Connected Account")
        r.line(f"• Up to {trial_cfg['max_templates']} Saved Messages & {trial_cfg['max_campaigns']} Auto Post")
        r.line("• AI Agent Helper & Group Auto-Posting Included")
        r.line("Locked during Free Trial:", icon="lock")
        r.line("• Scheduled Posts (Requires Premium / Ultra)")
        r.line("• Auto-Replies Suite (Requires Ultra Premium)")
        r.line("")
        r.line("Tap below to activate your free starter trial now!", icon="fire")
        kb = InlineKeyboardMarkup(
            [
                [make_button(f"Claim {FREE_TRIAL_DAYS}-Day Free Trial", "np:trial:claim", "claim_trial", style="success")],
                [make_button("View Premium Plans", "np:plans", "upgrade", style="primary")],
            ]
        )
        return r, kb

    async def _require_feature(
        self,
        cq: CallbackQuery,
        owner_id: int,
        feature: str | None = None,
    ) -> dict[str, Any] | None:
        """Gate bot UI features strictly by active subscription tier."""
        ent = await get_user_entitlement(self.db, self.cache, owner_id)
        if not ent["is_active"]:
            r = RichText()
            r.line("Plan Expired / Inactive", icon="expired")
            r.line("========================")
            r.line("Your NexaPilot plan is currently expired or inactive.", icon="warn")
            r.line("All campaigns, schedules, and auto-replies are paused until you renew.")
            r.line("Upgrade now or invite friends to earn free Premium days!", icon="gift")
            kb = InlineKeyboardMarkup(
                [
                    [make_button("Upgrade / Renew Now", "np:plans", "upgrade", style="success")],
                    [make_button("Refer & Earn Free Days", "np:ref", "referral", style="primary")],
                    [make_button("Main Menu", "np:home", "home", style="primary")],
                ]
            )
            await self.edit_ui(cq, r, kb)
            return None

        if feature == "schedules" and not ent["can_use_schedules"]:
            r = RichText()
            r.line("Premium Required — Scheduled Posts", icon="premium")
            r.line("===================================")
            r.line(f"Current Plan: {ent['plan_name']}", icon="timer")
            r.line("Scheduled Posts (one-time & recurring) unlock on Premium and Ultra Premium plans.", icon="lock")
            kb = InlineKeyboardMarkup(
                [
                    [make_button("Upgrade Now", "np:plans", "upgrade", style="success")],
                    [make_button("Refer & Earn Free Days", "np:ref", "referral", style="primary")],
                    [make_button("Main Menu", "np:home", "home", style="primary")],
                ]
            )
            await self.edit_ui(cq, r, kb)
            return None

        if feature == "auto_replies" and not ent["can_use_auto_replies"]:
            r = RichText()
            r.line("Ultra Premium Required — Auto-Replies", icon="ultra")
            r.line("======================================")
            r.line(f"Current Plan: {ent['plan_name']}", icon="timer")
            r.line("The full Auto-Replies suite (Mention, Welcome DM, Offline/Away, Keyword Replies) is exclusive to Ultra Premium.", icon="lock")
            kb = InlineKeyboardMarkup(
                [
                    [make_button("Upgrade to Ultra", "np:plans", "ultra", style="success")],
                    [make_button("Main Menu", "np:home", "home", style="primary")],
                ]
            )
            await self.edit_ui(cq, r, kb)
            return None

        return ent

    async def _finalize_verified_referral(self, referred_user_id: int) -> None:
        """Credit pending referrer once referred user passes channel verification."""
        referrer_id = await self.db.verify_referral_and_increment(referred_user_id)
        if not referrer_id:
            return
        reward_granted, new_count, new_ent = await process_referral_milestone(
            self.db, self.cache, referrer_id
        )
        try:
            r = RichText()
            if reward_granted and new_ent:
                r.line("Referral Reward Unlocked!", icon="gift")
                r.line(
                    f"You reached {new_count} verified referrals and earned +{REFERRAL_REWARD_DAYS} Days of {REFERRAL_REWARD_PLAN.title()}!",
                    icon="ok",
                )
                r.line(f"New Time Left: {new_ent['remaining_text']}", icon="timer")
            else:
                r.line("New Verified Referral!", icon="referral")
                r.line(f"Someone joined via your link! Progress: {build_progress_bar(new_count, REFERRALS_REQUIRED)}")
                r.line(f"Reach {REFERRALS_REQUIRED} referrals to unlock +{REFERRAL_REWARD_DAYS} Days {REFERRAL_REWARD_PLAN.title()}!", icon="gift")
            await self.send_ui(
                referrer_id,
                r,
                InlineKeyboardMarkup([[make_button("Refer & Earn", "np:ref", "referral", style="primary")]]),
            )
        except Exception as exc:
            logger.debug("Could not notify referrer %s: %s", referrer_id, exc)

    # -- Dashboard Rendering (Redis-Cached) --

    async def _build_dashboard(
        self, owner_user_id: int, first_name: str | None = None, *, force_refresh: bool = False
    ) -> tuple[RichText, InlineKeyboardMarkup]:
        if force_refresh:
            await self.cache.invalidate_user_cache(owner_user_id)

        ent = await get_user_entitlement(self.db, self.cache, owner_user_id, force_fresh=force_refresh)
        dash = None if force_refresh else await self.cache.get_user_cache(owner_user_id, "dashboard")
        if not isinstance(dash, dict):
            _, accounts = await self._get_owner_profile(owner_user_id)
            acc = accounts[0] if accounts else None
            if acc:
                uid = int(acc["telegram_user_id"])
                live = uid in self.manager.active_clients
                running_cmps = sum(
                    1
                    for o, t in self.manager._campaign_tasks.values()
                    if o == uid and not t.done()
                )
                tpls = await self._get_cached_templates(owner_user_id, uid)
                scheds = await self._get_cached_schedules(owner_user_id, uid)
                dash = {
                    "connected": True,
                    "uid": uid,
                    "username": acc.get("username"),
                    "live": live,
                    "slots_used": len(accounts),
                    "running_campaigns": running_cmps,
                    "templates_count": len(tpls),
                    "schedules_count": len(scheds),
                }
            else:
                dash = {
                    "connected": False,
                    "slots_used": 0,
                }
            await self.cache.set_user_cache(owner_user_id, "dashboard", dash)

        plan_icon = {
            "trial": "trial",
            "premium": "premium",
            "ultra": "ultra",
            "unlimited": "unlimited",
            "expired": "expired",
        }.get(ent["effective_plan"], "warn")

        r = RichText()
        r.line("🤖 NexaPilot — Buy-Sell Escrow & Group Panel")
        r.line("========================")
        if first_name:
            r.line(f"স্বাগতম, {first_name}!")
        r.line(
            "NexaPilot হলো টেলিগ্রাম কেনাবেচা গ্রুপের স্মার্ট Buy-Sell Escrow মাধ্যম ও এজেন্ট — "
            "ক্রেতা-বিক্রেতার ডিল গ্রুপের ভিতরে নিরাপদে হয়, ভেরিফাইড অ্যাডমিন টাকা ধরে রাখেন, "
            "আর NexaPilot ডিলের ধাপ, সঠিক ফি, হিসাব-নিকাশ, গ্রুপের নিয়ম, মডারেশন ও প্রাইভেট অ্যাডমিন নোটিফিকেশন পরিচালনা করে।"
        )
        r.line("")
        r.line("নিচের বাটন থেকে আপনার গ্রুপ যুক্ত করুন অথবা আপনার পরিচালিত গ্রুপের কন্ট্রোল প্যানেল খুলুন:")
        return r, self._main_menu_kb(ent)

    # -- /start Handler (Force-Join + Referral Deep Link + Claimable 7-Day Trial) --

    async def _handle_start(self, _client: BotClient, message: BotMessage) -> None:
        if not message.from_user:
            return
        owner_id = int(message.from_user.id)
        await self.cache.clear_fsm(owner_id)

        existing_user = await self.db.get_bot_user(owner_id)
        is_new_user = existing_user is None
        await self._ensure_bot_user(message.from_user)

        # Parse /start ref_<id> deep link for new users
        parts = (message.text or "").split(maxsplit=1)
        if is_new_user and len(parts) > 1 and parts[1].strip().startswith("ref_"):
            ref_raw = parts[1].strip()[4:]
            if ref_raw.isdigit():
                await self.db.record_pending_referral(int(ref_raw), owner_id)

        # 1. Force-Join Channel Verification
        if not await self._is_channel_member(owner_id):
            r, kb = self._build_force_join_screen(message.from_user.first_name)
            await self.send_ui(message.chat.id, r, kb)
            return

        # User is in channel: mark verified & credit any pending referral
        ent = await get_user_entitlement(self.db, self.cache, owner_id, force_fresh=True)
        if not ent["channel_verified"]:
            await self.db.update_bot_user(owner_id, {"channel_verified": True})
            await self.cache.invalidate_user_cache(owner_id, ("entitlement", "profile", "dashboard"))
            await self._finalize_verified_referral(owner_id)
            ent = await get_user_entitlement(self.db, self.cache, owner_id, force_fresh=True)

        # 2. Claimable 7-Day Free Trial Screen for eligible new users
        if not ent["trial_claimed"] and ent["raw_plan"] == "none":
            r, kb = self._build_claim_trial_screen(message.from_user.first_name)
            await self.send_ui(message.chat.id, r, kb)
            return

        # 3. Open Main Dashboard
        r, kb = await self._build_dashboard(owner_id, message.from_user.first_name)
        await self.send_ui(message.chat.id, r, kb)

    # -- Callback Router --

    async def _handle_callback(self, _client: BotClient, cq: CallbackQuery) -> None:
        if not cq.from_user or not cq.data:
            return
        owner_id = int(cq.from_user.id)
        await self._ensure_bot_user(cq.from_user)
        data = cq.data

        # Handle verify_join BEFORE generic cq.answer() so we can show popup alert if not joined
        if data == "np:verify_join":
            if not await self._is_channel_member(owner_id):
                try:
                    await cq.answer("Please join the channel first, then tap Verify!", show_alert=True)
                except Exception:
                    pass
                return
            try:
                await cq.answer("Membership verified!", show_alert=False)
            except Exception:
                pass
            await self.db.update_bot_user(owner_id, {"channel_verified": True})
            await self.cache.invalidate_user_cache(owner_id, ("entitlement", "profile", "dashboard"))
            await self._finalize_verified_referral(owner_id)
            ent = await get_user_entitlement(self.db, self.cache, owner_id, force_fresh=True)
            if not ent["trial_claimed"] and ent["raw_plan"] == "none":
                r, kb = self._build_claim_trial_screen(cq.from_user.first_name)
                await self.edit_ui(cq, r, kb)
            else:
                r, kb = await self._build_dashboard(owner_id, cq.from_user.first_name, force_refresh=True)
                await self.edit_ui(cq, r, kb)
            return

        try:
            await cq.answer()
        except Exception:
            pass

        try:
            # Admin payment approval callbacks (restricted strictly to ADMIN_USER_IDS)
            if data.startswith("np:admin:approve:"):
                await self._handle_admin_payment_decision(cq, owner_id, data.split(":")[-1], approve=True)
                return
            if data.startswith("np:admin:reject:"):
                await self._handle_admin_payment_decision(cq, owner_id, data.split(":")[-1], approve=False)
                return

            # Per-Group Onboarding, Paid Plans & Control Panel callbacks
            if data.startswith("np:gp:"):
                await self._handle_group_panel_callback(cq, owner_id, data)
                return

            if data.startswith("np:cancel:"):
                await self.cache.clear_fsm(owner_id)
                await self._cleanup_login(owner_id)
                data = data.split("np:cancel:", 1)[1] or "np:home"

            # ---- Trial Claim ----
            if data == "np:trial:claim":
                claimed, ent = await claim_free_trial(self.db, self.cache, owner_id)
                r, kb = await self._build_dashboard(owner_id, cq.from_user.first_name, force_refresh=True)
                await self.edit_ui(cq, r, kb)
                return

            # ---- Monetization, Plans, Referrals & Payments (Always Accessible) ----
            if data == "np:plans":
                await self._view_plans_menu(cq, owner_id)
                return
            if data == "np:ref":
                await self._view_referral_menu(cq, owner_id)
                return
            if data.startswith("np:pay:plan:"):
                await self._view_payment_methods(cq, owner_id, data.split(":")[-1])
                return

            # ---- Phase 1 Escrow & Moderation Inline Callbacks ----
            if data.startswith("np:esc:"):
                await self._handle_escrow_callback(cq, owner_id, data)
                return

            # ---- Autonomous AI Agent Menu & Controls ----
            if data == "np:agent":
                await self._view_agent_menu(cq, owner_id)
                return
            if data == "np:agent:toggle:enabled":
                await self._toggle_agent_flag(cq, owner_id, "enabled")
                return
            if data == "np:agent:toggle:auto":
                await self._toggle_agent_flag(cq, owner_id, "auto_reply_enabled")
                return
            if data == "np:agent:chat":
                await self._start_agent_chat(cq, owner_id)
                return
            if data == "np:agent:exit":
                await self.cache.clear_fsm(owner_id)
                await self._view_agent_menu(cq, owner_id)
                return
            if data == "np:agent:perms":
                await self._view_agent_perms(cq, owner_id)
                return
            if data.startswith("np:agent:perm:"):
                await self._toggle_agent_perm(cq, owner_id, data.split("np:agent:perm:", 1)[1])
                return
            if data == "np:agent:prompt":
                await self._view_agent_prompt_menu(cq, owner_id)
                return
            if data == "np:agent:set:prompt":
                await self._start_agent_text_edit(cq, owner_id, "agent_prompt_set")
                return
            if data == "np:agent:set:rules":
                await self._start_agent_text_edit(cq, owner_id, "agent_rules_set")
                return
            if data == "np:agent:logs":
                await self._view_agent_logs(cq, owner_id)
                return
            if data == "np:agent:jobs":
                await self._view_agent_jobs(cq, owner_id)
                return
            if data.startswith("np:agent:job:"):
                parts = data.split(":", 4)
                if len(parts) == 5:
                    _, _, _, act, jid = parts
                    await self._handle_agent_job_action(cq, owner_id, jid, act)
                return
            if data.startswith("np:pay:method:"):
                _, _, _, plan_key, method_key = data.split(":", 4)
                await self._view_payment_instructions(cq, owner_id, plan_key, method_key)
                return
            if data.startswith("np:pay:submit:"):
                _, _, _, plan_key, method_key = data.split(":", 4)
                await self._start_payment_proof_step(cq, owner_id, plan_key, method_key)
                return

            if data == "np:home":
                await self.cache.clear_fsm(owner_id)
                r, kb = await self._build_dashboard(owner_id, cq.from_user.first_name)
                await self.edit_ui(cq, r, kb)
                return

            if data == "np:home:refresh":
                await self.cache.clear_fsm(owner_id)
                r, kb = await self._build_dashboard(
                    owner_id, cq.from_user.first_name, force_refresh=True
                )
                await self.edit_ui(cq, r, kb)
                return

            # ---- Account Section ----
            if data == "np:acc":
                await self._view_account_menu(cq, owner_id)
            elif data == "np:acc:otp":
                if not await self._require_feature(cq, owner_id):
                    return
                await self._start_otp_login(cq, owner_id)
            elif data == "np:acc:resend":
                await self._resend_otp_login(cq, owner_id)
            elif data == "np:acc:str":
                if not await self._require_feature(cq, owner_id):
                    return
                await self._start_session_string_login(cq, owner_id)
            elif data == "np:acc:ping":
                await self._run_account_ping(cq, owner_id)
            elif data == "np:acc:disc":
                await self._confirm_disconnect_account(cq, owner_id)
            elif data == "np:acc:disc_ok":
                await self._execute_disconnect_account(cq, owner_id)

            # ---- Status & Health ----
            elif data == "np:status":
                await self._view_status(cq, owner_id)

            # ---- Templates Section (Active Plan Required) ----
            elif data == "np:tpl":
                if not await self._require_feature(cq, owner_id, "templates"):
                    return
                await self._view_templates_menu(cq, owner_id)
            elif data == "np:tpl:new":
                ent = await self._require_feature(cq, owner_id, "templates")
                if not ent:
                    return
                acc = await self._require_account(owner_id, cq=cq)
                if not acc:
                    return
                existing_tpls = await self._get_cached_templates(owner_id, int(acc["telegram_user_id"]))
                if len(existing_tpls) >= int(ent["max_templates"]):
                    r = RichText()
                    r.line("Saved Messages Limit Reached", icon="lock")
                    r.line(f"Your {ent['plan_name']} plan allows up to {ent['max_templates']} saved message(s).")
                    r.line("Upgrade your plan to save more messages!")
                    kb = InlineKeyboardMarkup(
                        [
                            [make_button("Upgrade Plan", "np:plans", "upgrade", style="success")],
                            [make_button("Back", "np:tpl", "back", style="primary")],
                        ]
                    )
                    await self.edit_ui(cq, r, kb)
                    return
                await self.cache.set_fsm(owner_id, {"flow": "tpl_new"})
                r = RichText()
                r.line("Save New Message", icon="tpl")
                r.line("Send your message with any Telegram Premium Custom Emojis and formatting.")
                r.line("NexaPilot saves it ready for Auto Post.")
                await self.edit_ui(cq, r, self._cancel_kb("np:tpl"))
            elif data.startswith("np:tpl:prev:"):
                await self._preview_template(cq, owner_id, data.split(":")[-1])
            elif data.startswith("np:tpl:del_ok:"):
                await self._delete_template(cq, owner_id, data.split(":")[-1])
            elif data.startswith("np:tpl:del:"):
                await self._confirm_delete_template(cq, owner_id, data.split(":")[-1])

            # ---- Campaigns Section (Active Plan Required) ----
            elif data == "np:cmp":
                if not await self._require_feature(cq, owner_id, "campaigns"):
                    return
                await self._view_campaigns_menu(cq, owner_id)
            elif data == "np:cmp:refresh":
                if not await self._require_feature(cq, owner_id, "campaigns"):
                    return
                await self.cache.invalidate_user_cache(owner_id, ("campaigns", "dashboard"))
                await self._view_campaigns_menu(cq, owner_id)
            elif data == "np:cmp:new":
                if not await self._require_feature(cq, owner_id, "campaigns"):
                    return
                await self._start_campaign_wizard(cq, owner_id)
            elif data.startswith("np:cmp:mode:"):
                await self._wizard_pick_mode(cq, owner_id, data.split(":")[-1])
            elif data.startswith("np:cmp:folder:"):
                await self._wizard_pick_folder(cq, owner_id, int(data.split(":")[-1]))
            elif data == "np:cmp:scan":
                if not await self._require_feature(cq, owner_id, "campaigns"):
                    return
                await self._run_scan_groups(cq, owner_id)
            elif data.startswith("np:cmp:view:"):
                if not await self._require_feature(cq, owner_id, "campaigns"):
                    return
                await self._view_campaign_detail(cq, owner_id, data.split(":")[-1])
            elif data.startswith("np:cmp:start:"):
                if not await self._require_feature(cq, owner_id, "campaigns"):
                    return
                await self._action_campaign(cq, owner_id, data.split(":")[-1], "start")
            elif data.startswith("np:cmp:pause:"):
                await self._action_campaign(cq, owner_id, data.split(":")[-1], "pause")
            elif data.startswith("np:cmp:stop:"):
                await self._action_campaign(cq, owner_id, data.split(":")[-1], "stop")
            elif data.startswith("np:cmp:block:"):
                await self._action_campaign(cq, owner_id, data.split(":")[-1], "block")
            elif data.startswith("np:cmp:unblock:"):
                await self._action_campaign(cq, owner_id, data.split(":")[-1], "unblock")
            elif data.startswith("np:cmp:rescan:"):
                if not await self._require_feature(cq, owner_id, "campaigns"):
                    return
                await self._action_campaign(cq, owner_id, data.split(":")[-1], "rescan")
            elif data.startswith("np:cmp:groups:"):
                await self._view_campaign_groups(cq, owner_id, data.split(":")[-1])
            elif data.startswith("np:cmp:del_ok:"):
                await self._action_campaign(cq, owner_id, data.split(":")[-1], "del")
            elif data.startswith("np:cmp:del:"):
                await self._confirm_delete_campaign(cq, owner_id, data.split(":")[-1])

            # ---- Auto-Replies Section (Ultra Premium Required) ----
            elif data == "np:auto":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._view_auto_menu(cq, owner_id)
            elif data == "np:mention":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._view_mention_menu(cq, owner_id)
            elif data == "np:mention:toggle":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._toggle_mention(cq, owner_id)
            elif data == "np:mention:set":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._prompt_set_auto(cq, owner_id, "mention_set", "Mention Auto-Reply")
            elif data == "np:welcome":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._view_welcome_menu(cq, owner_id)
            elif data == "np:welcome:toggle":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._toggle_welcome(cq, owner_id)
            elif data == "np:welcome:set":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._prompt_set_auto(cq, owner_id, "welcome_set", "Welcome DM Auto-Reply")
            elif data == "np:welcome:reset":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._reset_welcome(cq, owner_id)
            elif data == "np:offline":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._view_offline_menu(cq, owner_id)
            elif data == "np:offline:toggle":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._toggle_offline(cq, owner_id)
            elif data == "np:offline:mode":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._switch_offline_mode(cq, owner_id)
            elif data == "np:offline:set":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._prompt_set_auto(cq, owner_id, "offline_set", "Offline / Away DM")
            elif data == "np:offline:cd":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                acc = await self._require_account(owner_id, cq=cq)
                if not acc:
                    return
                await self.cache.set_fsm(owner_id, {"flow": "offline_cd"})
                r = RichText()
                r.line("Set Offline Cooldown", icon="sched")
                r.line(
                    f"Send cooldown in seconds ({MIN_OFFLINE_COOLDOWN_SECONDS}–{MAX_OFFLINE_COOLDOWN_SECONDS}, e.g. 300):"
                )
                await self.edit_ui(cq, r, self._cancel_kb("np:offline"))
            elif data == "np:kw":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                await self._view_keywords_menu(cq, owner_id)
            elif data == "np:kw:new":
                if not await self._require_feature(cq, owner_id, "auto_replies"):
                    return
                acc = await self._require_account(owner_id, cq=cq)
                if not acc:
                    return
                await self.cache.set_fsm(owner_id, {"flow": "kw_new"})
                r = RichText()
                r.line("Add Keyword Auto-Reply", icon="auto")
                r.line("Send in format:")
                r.line("keyword | TEMPLATE_ID")
                r.line("OR: keyword | Your custom reply with Premium Emojis")
                await self.edit_ui(cq, r, self._cancel_kb("np:kw"))
            elif data.startswith("np:kw:del:"):
                await self._delete_keyword_by_id(cq, owner_id, int(data.split(":")[-1]))

            # ---- Schedules Section (Premium / Ultra Required) ----
            elif data == "np:sched":
                if not await self._require_feature(cq, owner_id, "schedules"):
                    return
                await self._view_schedules_menu(cq, owner_id)
            elif data == "np:sched:once":
                if not await self._require_feature(cq, owner_id, "schedules"):
                    return
                acc = await self._require_account(owner_id, cq=cq)
                if not acc:
                    return
                await self.cache.set_fsm(owner_id, {"flow": "sched_once"})
                r = RichText()
                r.line("New One-Time Scheduled Post", icon="sched")
                r.line(f"Timezone: {self.manager.tz.key}")
                r.line("Send in format:")
                r.line("TEMPLATE_ID CHAT_ID YYYY-MM-DD HH:MM")
                r.line("Example: TPL-4F9A2B -1001234567890 2026-12-01 18:30")
                await self.edit_ui(cq, r, self._cancel_kb("np:sched"))
            elif data == "np:sched:every":
                if not await self._require_feature(cq, owner_id, "schedules"):
                    return
                acc = await self._require_account(owner_id, cq=cq)
                if not acc:
                    return
                await self.cache.set_fsm(owner_id, {"flow": "sched_every"})
                r = RichText()
                r.line("New Recurring Scheduled Post", icon="sched")
                r.line("Send in format:")
                r.line("TEMPLATE_ID CHAT_ID MINUTES")
                r.line("Example: TPL-4F9A2B -1001234567890 60")
                await self.edit_ui(cq, r, self._cancel_kb("np:sched"))
            elif data.startswith("np:sched:del:"):
                await self._cancel_schedule(cq, owner_id, int(data.split(":")[-1]))

        except Exception as exc:
            logger.exception("Callback error (%s) for owner=%s: %s", data, owner_id, exc)
            r = RichText().line(f"Action failed: {exc}", icon="err")
            await self.send_ui(cq.message.chat.id, r, self._main_menu_kb())

    # -- Account Views, Ping & Real Telegram Logout --

    async def _check_account_limit(self, cq: CallbackQuery, owner_user_id: int) -> bool:
        ent = await get_user_entitlement(self.db, self.cache, owner_user_id)
        if not ent["is_active"]:
            await self._require_feature(cq, owner_user_id)
            return False
        _, accounts = await self._get_owner_profile(owner_user_id)
        max_acc = int(ent["max_accounts"])
        if len(accounts) >= max_acc:
            r = RichText()
            r.line("Account Limit Reached", icon="lock")
            r.line(f"Your {ent['plan_name']} plan allows {max_acc} account(s) (used: {len(accounts)}/{max_acc}).")
            r.line("Upgrade to Ultra Premium for more account slots, or Disconnect & Logout your current account.")
            kb = InlineKeyboardMarkup(
                [
                    [make_button("Upgrade Plan", "np:plans", "upgrade", style="success")],
                    [make_button("My Account", "np:acc", "my_account", style="primary")],
                    [make_button("Main Menu", "np:home", "home", style="primary")],
                ]
            )
            await self.edit_ui(cq, r, kb)
            return False
        return True

    async def _view_account_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        bot_user, accounts = await self._get_owner_profile(owner_id)
        acc = accounts[0] if accounts else None

        r = RichText()
        r.line("My Account", icon="acc")
        r.line(f"Plan Limit: {len(accounts)}/{bot_user.get('max_accounts', 1)} Account")
        if acc:
            uid = int(acc["telegram_user_id"])
            live = uid in self.manager.active_clients
            uname = f"@{acc['username']}" if acc.get("username") else "none"
            r.line(
                f"Connected ID: {uid} ({uname})",
                icon="connected" if live else "disconnected",
            )
            r.line(f"Source: {acc.get('source')} | Live: {'ONLINE' if live else 'OFFLINE'}")
            kb = InlineKeyboardMarkup(
                [
                    [
                        make_button("Health & Ping", "np:acc:ping", "ping", style="primary"),
                        make_button("Disconnect & Logout", "np:acc:disc", "disconnect_logout", style="danger"),
                    ],
                    [make_button("Add Account", "np:acc:otp", "connect_otp", style="success")],
                    [make_button("Main Menu", "np:home", "home", style="primary")],
                ]
            )
        else:
            r.line("Account: Not Connected (0/1)", icon="disconnected")
            r.line("Choose how you want to connect your Telegram account:")
            kb = InlineKeyboardMarkup(
                [
                    [make_button("Login with Phone & OTP", "np:acc:otp", "connect_otp", style="success")],
                    [make_button("Connect with Session String", "np:acc:str", "connect_string", style="success")],
                    [make_button("Main Menu", "np:home", "home", style="primary")],
                ]
            )
        await self.edit_ui(cq, r, kb)

    async def _run_account_ping(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        uclient = self.manager.active_clients.get(uid)
        tpls = await self._get_cached_templates(owner_id, uid)
        scheds = await self._get_cached_schedules(owner_id, uid)
        cmps = await self._get_cached_campaigns(owner_id, uid)
        run_cmps = sum(1 for c in cmps if c.get("status") == "running")

        r = RichText()
        r.line("Account Health & Ping", icon="ping")
        if uclient is None:
            r.line(f"Account {uid}: OFFLINE (not running in memory)", icon="disconnected")
        else:
            t0 = time.monotonic()
            try:
                me = await uclient.get_me()
                ms = int((time.monotonic() - t0) * 1000)
                r.line(f"Account @{me.username or me.id}: ONLINE", icon="connected")
                r.line(f"Telegram API Latency: {ms} ms", icon="ok")
            except Exception as exc:
                from userbot import DEAD_SESSION_ERRORS

                if isinstance(exc, DEAD_SESSION_ERRORS):
                    await self.manager.handle_session_revoked(
                        uid,
                        f"Health ping: {type(exc).__name__}",
                        owner_user_id=owner_id,
                    )
                    r.line("Session was logged out or revoked by Telegram.", icon="disconnected")
                    r.line("Your account slot is now free — reconnect anytime.", icon="ok")
                else:
                    r.line(f"Ping failed: {exc}", icon="err")

        r.line(
            f"Active Campaigns: {run_cmps}/{len(cmps)} | Templates: {len(tpls)} | Schedules: {len(scheds)}",
            icon="stat",
        )
        kb = InlineKeyboardMarkup(
            [
                [make_button("Ping Again", "np:acc:ping", "refresh", style="primary")],
                [
                    make_button("My Account", "np:acc", "my_account", style="primary"),
                    make_button("Main Menu", "np:home", "home", style="primary"),
                ],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _start_otp_login(self, cq: CallbackQuery, owner_id: int) -> None:
        if not await self._check_account_limit(cq, owner_id):
            return
        await self._cleanup_login(owner_id)
        await self.cache.set_fsm(owner_id, {"flow": "login_phone"})
        r = RichText()
        r.line("Connect Account — Step 1", icon="acc")
        r.line("Send your phone number with country code (e.g. +8801700000000):")
        await self.edit_ui(cq, r, self._cancel_kb("np:acc"))

    async def _resend_otp_login(self, cq: CallbackQuery, owner_id: int) -> None:
        entry = self._pending_logins.get(owner_id)
        if not entry:
            r = RichText().line("Login session expired. Please start again.", icon="warn")
            await self.edit_ui(
                cq,
                r,
                InlineKeyboardMarkup([[make_button("Try Again", "np:acc:otp", "connect_otp", style="success")]]),
            )
            return
        try:
            sent = await entry["client"].resend_code(entry["phone"], entry["hash"])
            entry["hash"] = sent.phone_code_hash
            entry["created_at"] = time.monotonic()
            delivery = getattr(getattr(sent, "type", None), "name", "UNKNOWN")
            r = RichText()
            r.line(f"OTP Resent! Delivery: {delivery}", icon="ok")
            r.line("IMPORTANT: Send the OTP with SPACES between digits (e.g. 1 2 3 4 5 or 12 345).", icon="warn")
            r.line("Spaces prevent Telegram's anti-code-sharing filter from blocking your login code.")
            await self.edit_ui(cq, r, self._cancel_kb("np:acc"))
        except Exception as exc:
            r = RichText().line(f"Resend failed: {exc}", icon="err")
            await self.edit_ui(cq, r, self._cancel_kb("np:acc"))

    async def _start_session_string_login(self, cq: CallbackQuery, owner_id: int) -> None:
        if not await self._check_account_limit(cq, owner_id):
            return
        await self.cache.set_fsm(owner_id, {"flow": "login_session_string"})
        r = RichText()
        r.line("Connect via Session String", icon="lock")
        r.line("Paste your Pyrogram / Kurigram session_string below.")
        r.line("Your message will be deleted immediately after saving for security.")
        await self.edit_ui(cq, r, self._cancel_kb("np:acc"))

    async def _confirm_disconnect_account(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        uname = f"@{acc['username']}" if acc.get("username") else str(uid)
        r = RichText()
        r.line("Confirm Disconnect & Logout", icon="logout")
        r.line(f"Account: {uname} [{uid}]")
        r.line("This will:")
        r.line("• Stop all running campaigns, schedules & auto-replies")
        r.line("• Terminate this session from Telegram Settings -> Devices")
        r.line("• Free your 0/1 account slot")
        kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Confirm Logout", "np:acc:disc_ok", "confirm", style="danger"),
                    make_button("Cancel", "np:acc", "cancel", style="primary"),
                ]
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _execute_disconnect_account(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        await self.edit_ui(
            cq,
            RichText().line("Logging out from Telegram & stopping all jobs...", icon="loading"),
        )
        logged_out = await self.manager.logout_and_disconnect_client(uid)
        await self.db.deactivate_owner_account(owner_id, uid)
        await self.cache.invalidate_user_cache(owner_id)

        bot_user = await self.db.get_bot_user(owner_id) or {"max_accounts": 1}
        r = RichText()
        r.line("Account Disconnected & Logged Out", icon="ok")
        r.line(
            "Telegram Device Session: Terminated"
            if logged_out
            else "Telegram Device Session: Already revoked/offline",
            icon="logout",
        )
        r.line(
            f"Account: Not Connected (0/{bot_user.get('max_accounts', 1)})",
            icon="disconnected",
        )
        r.line("You can now connect a different account anytime.")
        kb = InlineKeyboardMarkup(
            [
                [make_button("Connect Account", "np:acc", "connect_otp", style="success")],
                [make_button("Main Menu", "np:home", "home", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    # -- Status & Health --

    async def _view_status(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        live = uid in self.manager.active_clients
        settings = await self._get_cached_settings(owner_id, uid)
        tpls = await self._get_cached_templates(owner_id, uid)
        scheds = await self._get_cached_schedules(owner_id, uid)
        cmps = await self._get_cached_campaigns(owner_id, uid)
        run_cmps = sum(1 for c in cmps if c.get("status") == "running")

        m_on = settings["mention_enabled"]
        m_tpl = settings["mention_template_id"]
        w_on = settings["welcome_enabled"]
        w_tpl = settings["welcome_template_id"]
        o_on = settings["offline_enabled"]
        o_mode = settings["offline_mode"]
        o_tpl = settings["offline_template_id"]
        o_cd = settings["offline_cooldown_seconds"]
        kws = settings["keyword_replies"]

        r = RichText()
        r.line("Account Status & Health", icon="stat")
        r.line("========================")
        r.line(
            f"Account: {uid} (@{acc.get('username') or 'none'})",
            icon="connected" if live else "disconnected",
        )
        r.line(f"Live Client: {'ONLINE' if live else 'OFFLINE'} | TZ: {self.manager.tz.key}")
        r.line(f"Redis Fast-UI Cache: {'CONNECTED' if self.cache.is_connected else 'FALLBACK'}")
        r.line(f"Templates: {len(tpls)} | Keywords: {len(kws)} | Schedules: {len(scheds)}")
        r.line(f"Campaigns: {len(cmps)} total ({run_cmps} running)", icon="cmp")
        r.line(f"Mention: {'ON (' + str(m_tpl) + ')' if m_on else 'OFF'}")
        r.line(f"Welcome: {'ON (' + str(w_tpl) + ')' if w_on else 'OFF'}")
        r.line(
            f"Offline: {'ON [' + o_mode + '] (' + str(o_tpl) + f', {o_cd}s)' if o_on else 'OFF'}"
        )

        kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Live Ping", "np:acc:ping", "ping", style="primary"),
                    make_button("Refresh", "np:status", "refresh", style="primary"),
                ],
                [make_button("Main Menu", "np:home", "home", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    # -- Templates (with Preview & 2-Step Delete Confirmation) --

    async def _view_templates_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        tpls = await self._get_cached_templates(owner_id, uid)

        r = RichText()
        r.line(f"My Messages ({len(tpls)})", icon="tpl")
        rows: list[list[InlineKeyboardButton]] = [
            [make_button("+ Save New Message", "np:tpl:new", "create_new", style="success")]
        ]
        if not tpls:
            r.line("No saved messages yet. Tap '+ Save New Message' to save your first post.")
        else:
            for t in tpls[:10]:
                ecnt = count_custom_emojis(t.get("entities_json"))
                prev = t["text"].replace("\n", " ")[:32]
                r.line(f"• {t['id']} (Emojis: {ecnt}) — {prev}")
                rows.append(
                    [
                        make_button(f"Preview {t['id']}", f"np:tpl:prev:{t['id']}", "preview", style="primary"),
                        make_button("Delete", f"np:tpl:del:{t['id']}", "delete", style="danger"),
                    ]
                )
        rows.append([make_button("Main Menu", "np:home", "home", style="primary")])
        await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))

    async def _preview_template(self, cq: CallbackQuery, owner_id: int, tpl_id: str) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        tpl = await self.db.get_template(uid, tpl_id)
        if not tpl:
            return
        ents = deserialize_to_ftmgram_entities(tpl.get("entities_json"))
        try:
            await self.client.send_message(
                chat_id=cq.message.chat.id,
                text=tpl["text"],
                entities=ents or None,
                parse_mode=BotParseMode.DISABLED,
            )
        except Exception as exc:
            logger.warning("Template preview with entities failed: %s", exc)
            await self.client.send_message(
                chat_id=cq.message.chat.id,
                text=tpl["text"],
                parse_mode=BotParseMode.DISABLED,
            )

    async def _confirm_delete_template(
        self, cq: CallbackQuery, owner_id: int, tpl_id: str
    ) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        r = RichText()
        r.line(f"Delete Saved Message {tpl_id}?", icon="warn")
        r.line("This action cannot be undone.")
        kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Confirm Delete", f"np:tpl:del_ok:{tpl_id}", "confirm", style="danger"),
                    make_button("Cancel", "np:tpl", "cancel", style="primary"),
                ]
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _delete_template(self, cq: CallbackQuery, owner_id: int, tpl_id: str) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        await self.db.delete_template(uid, tpl_id)
        self.manager._template_cache.setdefault(uid, {}).pop(tpl_id.upper(), None)
        await self.cache.invalidate_user_cache(owner_id, ("templates", "dashboard"))
        await self._view_templates_menu(cq, owner_id)

    # -- Campaigns / Auto Post (Quick Controls + Refresh + 2-Step Delete) --

    async def _view_campaigns_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        cmps = await self._get_cached_campaigns(owner_id, uid)

        r = RichText()
        r.line(f"Auto Posts ({len(cmps)})", icon="cmp")
        r.line("1. Pick a message -> 2. Select groups -> 3. Tap Start")
        rows: list[list[InlineKeyboardButton]] = [
            [
                make_button("+ New Auto Post", "np:cmp:new", "create_new", style="success"),
                make_button("Scan Groups", "np:cmp:scan", "scan_groups", style="primary"),
            ]
        ]
        if not cmps:
            r.line("No Auto Posts yet. Tap '+ New Auto Post' to start posting.")
        else:
            for c in cmps[:10]:
                st = str(c["status"]).upper()
                g_cnt = len(c.get("target_groups") or [])
                icon = "cmp_running" if st == "RUNNING" else "cmp_paused"
                r.line(
                    f"{c['id']} [{st}] {c['name']} — {g_cnt} grp | Sent: {c.get('total_sent', 0)}",
                    icon=icon,
                )
                rows.append(
                    [
                        make_button(
                            f"{c['id']} ({st}) — {c['name'][:20]}",
                            f"np:cmp:view:{c['id']}",
                            "manage",
                            style="primary",
                        )
                    ]
                )
        rows.append(
            [
                make_button("Refresh", "np:cmp:refresh", "refresh", style="primary"),
                make_button("Main Menu", "np:home", "home", style="primary"),
            ]
        )
        await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))

    async def _view_campaign_detail(
        self, cq: CallbackQuery, owner_id: int, cmp_id: str
    ) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        c = await self.db.get_campaign(cmp_id, uid)
        if not c:
            await self._view_campaigns_menu(cq, owner_id)
            return
        st = str(c["status"]).upper()
        groups = c.get("target_groups") or []
        rep = (
            f"Every {c['repeat_interval_minutes']}m"
            if c.get("repeat_interval_minutes", 0) > 0
            else "One-time"
        )

        r = RichText()
        r.line(
            f"Auto Post {c['id']} — {c['name']}",
            icon="cmp_running" if st == "RUNNING" else "cmp_paused",
        )
        r.line(f"Status: {st} | Message: {c['template_id']}")
        r.line(
            f"Mode: {c['target_mode']}"
            + (f" (Folder: {c['folder_name']})" if c.get("folder_name") else "")
        )
        r.line(f"Groups: {len(groups)} | Delay: {c['delay_seconds']}s | Repeat: {rep}")
        r.line(f"Sent: {c.get('total_sent', 0)} | Failed: {c.get('total_failed', 0)}", icon="stat")

        ctrl_row: list[InlineKeyboardButton] = []
        if st == "RUNNING":
            ctrl_row.append(make_button("Pause", f"np:cmp:pause:{c['id']}", "pause", style="danger"))
            ctrl_row.append(make_button("Stop", f"np:cmp:stop:{c['id']}", "stop", style="danger"))
            ctrl_row.append(make_button("Block", f"np:cmp:block:{c['id']}", "block", style="danger"))
        elif st == "BLOCKED":
            ctrl_row.append(make_button("Unblock", f"np:cmp:unblock:{c['id']}", "unblock", style="success"))
        else:
            ctrl_row.append(make_button("Start Auto Post", f"np:cmp:start:{c['id']}", "launch_resume", style="success"))
            ctrl_row.append(make_button("Block", f"np:cmp:block:{c['id']}", "block", style="danger"))

        kb = InlineKeyboardMarkup(
            [
                ctrl_row,
                [
                    make_button("Groups", f"np:cmp:groups:{c['id']}", "groups", style="primary"),
                    make_button("Rescan", f"np:cmp:rescan:{c['id']}", "rescan", style="primary"),
                    make_button("Refresh", f"np:cmp:view:{c['id']}", "refresh", style="primary"),
                ],
                [make_button("Delete Auto Post", f"np:cmp:del:{c['id']}", "delete", style="danger")],
                [make_button("Back to Auto Posts", "np:cmp", "back", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _confirm_delete_campaign(
        self, cq: CallbackQuery, owner_id: int, cmp_id: str
    ) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        r = RichText()
        r.line(f"Delete Auto Post {cmp_id}?", icon="warn")
        r.line("This stops the Auto Post and permanently removes it.")
        kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Confirm Delete", f"np:cmp:del_ok:{cmp_id}", "confirm", style="danger"),
                    make_button("Cancel", f"np:cmp:view:{cmp_id}", "cancel", style="primary"),
                ]
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _view_campaign_groups(
        self, cq: CallbackQuery, owner_id: int, cmp_id: str
    ) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        c = await self.db.get_campaign(cmp_id, uid)
        if not c:
            return
        groups = c.get("target_groups") or []
        r = RichText()
        r.line(f"Matched Groups for {cmp_id} ({len(groups)})", icon="cmp")
        for i, g in enumerate(groups[:25], 1):
            tag = f"@{g['username']}" if g.get("username") else "Private"
            r.line(f"{i}. {g['title']} ({tag}) | {g['chat_id']}")
        if len(groups) > 25:
            r.line(f"...and {len(groups) - 25} more.")
        kb = InlineKeyboardMarkup([[make_button("Back", f"np:cmp:view:{cmp_id}", "back", style="primary")]])
        await self.edit_ui(cq, r, kb)

    async def _action_campaign(
        self, cq: CallbackQuery, owner_id: int, cmp_id: str, action: str
    ) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        c = await self.db.get_campaign(cmp_id, uid)
        if not c:
            await self._view_campaigns_menu(cq, owner_id)
            return

        if action == "start":
            if c.get("status") != "blocked" and (c.get("target_groups") or []):
                await self.db.update_campaign(cmp_id, {"status": "running"}, uid)
                self.manager._spawn_campaign_task(cmp_id, uid)
        elif action == "pause":
            await self.db.update_campaign(cmp_id, {"status": "paused"}, uid)
            await self.manager._cancel_campaign_task(cmp_id)
        elif action == "stop":
            await self.db.update_campaign(cmp_id, {"status": "stopped"}, uid)
            await self.manager._cancel_campaign_task(cmp_id)
        elif action == "block":
            await self.db.update_campaign(cmp_id, {"status": "blocked"}, uid)
            await self.manager._cancel_campaign_task(cmp_id)
        elif action == "unblock":
            await self.db.update_campaign(cmp_id, {"status": "paused"}, uid)
        elif action == "rescan":
            uclient = self.manager.active_clients.get(uid)
            if uclient:
                matched = await self.manager._discover_groups(
                    uclient,
                    c["target_mode"],
                    c.get("folder_name"),
                    c.get("keywords"),
                    int(c.get("max_groups", 0)),
                )
                await self.db.update_campaign(cmp_id, {"target_groups": matched}, uid)
        elif action == "del":
            await self.manager._cancel_campaign_task(cmp_id)
            await self.db.delete_campaign(cmp_id, uid)
            await self.cache.invalidate_user_cache(owner_id, ("campaigns", "dashboard"))
            await self._view_campaigns_menu(cq, owner_id)
            return

        await self.cache.invalidate_user_cache(owner_id, ("campaigns", "dashboard"))
        await self._view_campaign_detail(cq, owner_id, cmp_id)

    async def _run_scan_groups(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        uclient = self.manager.active_clients.get(uid)
        if not uclient:
            r = RichText().line("Your userbot client is offline. Reconnect first.", icon="warn")
            await self.edit_ui(
                cq, r, InlineKeyboardMarkup([[make_button("Back", "np:cmp", "back", style="primary")]])
            )
            return

        await self.edit_ui(
            cq, RichText().line("Scanning public & private Buy/Sell groups...", icon="loading")
        )
        folders = await self.manager._get_telegram_folders(uclient)
        matched = await self.manager._discover_groups(uclient, "buysell", max_groups=0)
        pub = sum(1 for g in matched if not g.get("is_private"))
        priv = sum(1 for g in matched if g.get("is_private"))

        r = RichText()
        r.line(f"Buy/Sell Group Scan ({len(matched)} matched)", icon="ok")
        r.line(f"Public: {pub} | Private: {priv}")
        r.line(f"Folders: {', '.join(f['title'] for f in folders) if folders else 'None'}")
        for i, g in enumerate(matched[:20], 1):
            tag = f"@{g['username']}" if g.get("username") else "Private"
            r.line(f"{i}. {g['title']} ({tag}) | {g['chat_id']}")
        if len(matched) > 20:
            r.line(f"...and {len(matched) - 20} more.")
        kb = InlineKeyboardMarkup(
            [
                [make_button("+ New Auto Post", "np:cmp:new", "create_new", style="success")],
                [make_button("Back", "np:cmp", "back", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _start_campaign_wizard(self, cq: CallbackQuery, owner_id: int) -> None:
        ent = await self._require_feature(cq, owner_id, "campaigns")
        if not ent:
            return
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        existing_cmps = await self._get_cached_campaigns(owner_id, uid)
        if len(existing_cmps) >= int(ent["max_campaigns"]):
            r = RichText()
            r.line("Auto Post Limit Reached", icon="lock")
            r.line(f"Your {ent['plan_name']} plan allows up to {ent['max_campaigns']} Auto Post(s).")
            r.line("Upgrade your plan to run more Auto Posts simultaneously!")
            kb = InlineKeyboardMarkup(
                [
                    [make_button("Upgrade Plan", "np:plans", "upgrade", style="success")],
                    [make_button("Back", "np:cmp", "back", style="primary")],
                ]
            )
            await self.edit_ui(cq, r, kb)
            return

        tpls = await self._get_cached_templates(owner_id, uid)
        if not tpls:
            r = RichText()
            r.line("Save a Message First", icon="warn")
            r.line("You need at least 1 saved message before creating an Auto Post.")
            kb = InlineKeyboardMarkup(
                [
                    [make_button("+ Save New Message", "np:tpl:new", "create_new", style="success")],
                    [make_button("Back", "np:cmp", "back", style="primary")],
                ]
            )
            await self.edit_ui(cq, r, kb)
            return

        await self.cache.set_fsm(owner_id, {"flow": "cmp_wiz", "step": "name", "data": {}})
        r = RichText()
        r.line("New Auto Post — Step 1/6", icon="cmp")
        r.line("Send a short name for this Auto Post (e.g. Daily BuySell Post):")
        await self.edit_ui(cq, r, self._cancel_kb("np:cmp"))

    async def _wizard_pick_mode(
        self, cq: CallbackQuery, owner_id: int, mode: str
    ) -> None:
        st = await self.cache.get_fsm(owner_id)
        if not st or st.get("flow") != "cmp_wiz":
            return
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        st["data"]["target_mode"] = mode
        st["data"]["folder_name"] = None
        st["data"]["keywords"] = []

        if mode in ("folder", "folder_buysell"):
            uclient = self.manager.active_clients.get(uid)
            folders = await self.manager._get_telegram_folders(uclient) if uclient else []
            if not folders:
                r = RichText().line(
                    "No Telegram Folders found on your account. Pick Buy & Sell or Custom Keywords.",
                    icon="warn",
                )
                await self.edit_ui(cq, r, self._cancel_kb("np:cmp"))
                return
            st["folders"] = [{"title": f["title"]} for f in folders[:12]]
            await self.cache.set_fsm(owner_id, st)
            rows = [
                [make_button(f["title"], f"np:cmp:folder:{idx}", "folder", style="primary")]
                for idx, f in enumerate(st["folders"])
            ]
            rows.append([make_button("Cancel", "np:cancel:np:cmp", "cancel", style="danger")])
            r = RichText().line("Step 3b — Select Telegram Folder:", icon="cmp")
            await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))
            return

        if mode == "keywords":
            st["step"] = "keywords"
            await self.cache.set_fsm(owner_id, st)
            r = RichText()
            r.line("Step 3b — Custom Keywords", icon="cmp")
            r.line("Send comma-separated English keywords (e.g. buy, sell, crypto, market):")
            await self.edit_ui(cq, r, self._cancel_kb("np:cmp"))
            return

        st["step"] = "max_groups"
        await self.cache.set_fsm(owner_id, st)
        r = RichText()
        r.line("Step 4/6 — Max Group Limit", icon="cmp")
        r.line("Send max number of groups (e.g. 20), or 0 for all matched groups:")
        await self.edit_ui(cq, r, self._cancel_kb("np:cmp"))

    async def _wizard_pick_folder(
        self, cq: CallbackQuery, owner_id: int, idx: int
    ) -> None:
        st = await self.cache.get_fsm(owner_id)
        if not st or st.get("flow") != "cmp_wiz":
            return
        folders = st.get("folders") or []
        if not (0 <= idx < len(folders)):
            return
        st["data"]["folder_name"] = folders[idx]["title"]
        st["step"] = "max_groups"
        await self.cache.set_fsm(owner_id, st)
        r = RichText()
        r.line(f"Selected Folder: {folders[idx]['title']}", icon="ok")
        r.line("Step 4/6 — Max Group Limit")
        r.line("Send max number of groups (e.g. 20), or 0 for all matched groups:")
        await self.edit_ui(cq, r, self._cancel_kb("np:cmp"))

    # -- Auto-Replies (Mention, Welcome, Offline, Keywords) --

    async def _view_auto_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        r = RichText()
        r.line("Auto-Reply Controls", icon="auto")
        r.line("Select an automation to configure:")
        kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Mention Reply", "np:mention", "mention", style="primary"),
                    make_button("Welcome DM", "np:welcome", "welcome", style="primary"),
                ],
                [
                    make_button("Offline / Away", "np:offline", "offline", style="primary"),
                    make_button("Keyword Rules", "np:kw", "keywords", style="primary"),
                ],
                [make_button("Main Menu", "np:home", "home", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _prompt_set_auto(
        self, cq: CallbackQuery, owner_id: int, flow: str, title: str
    ) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        await self.cache.set_fsm(owner_id, {"flow": flow})
        r = RichText()
        r.line(f"Set {title}", icon="auto")
        r.line(
            "Send a saved Template ID (e.g. TPL-4F9A2B), OR send any custom message with Premium Custom Emojis directly."
        )
        await self.edit_ui(cq, r, self._cancel_kb("np:auto"))

    async def _view_mention_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        settings = await self._get_cached_settings(owner_id, uid)
        enabled = settings["mention_enabled"]
        tpl_id = settings["mention_template_id"]
        r = RichText()
        r.line("Mention Auto-Reply", icon="auto")
        r.line(
            f"Status: {'ON' if enabled else 'OFF'} | Template: {tpl_id or 'None'}",
            icon="ok" if enabled else "warn",
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Set Message", "np:mention:set", "manage", style="primary"),
                    make_button(
                        "Turn OFF" if enabled else "Turn ON",
                        "np:mention:toggle",
                        "toggle_off" if enabled else "toggle_on",
                        style="danger" if enabled else "success",
                    ),
                ],
                [make_button("Back", "np:auto", "back", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _toggle_mention(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        enabled, tpl_id = self.manager._mention_cache.get(uid, (False, None))
        if not enabled and not tpl_id:
            await self._prompt_set_auto(cq, owner_id, "mention_set", "Mention Auto-Reply")
            return
        new_state = not enabled
        await self.db.set_mention_config(uid, enabled=new_state)
        self.manager._mention_cache[uid] = (new_state, tpl_id)
        await self.cache.invalidate_user_cache(owner_id, ("settings", "dashboard"))
        await self._view_mention_menu(cq, owner_id)

    async def _view_welcome_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        settings = await self._get_cached_settings(owner_id, uid)
        enabled = settings["welcome_enabled"]
        tpl_id = settings["welcome_template_id"]
        cnt = len(self.manager._welcomed_users_cache.get(uid, set()))
        r = RichText()
        r.line("Welcome DM Auto-Reply", icon="spark")
        r.line(
            f"Status: {'ON' if enabled else 'OFF'} | Template: {tpl_id or 'None'}",
            icon="ok" if enabled else "warn",
        )
        r.line(f"Welcomed Users Tracked: {cnt}")
        kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Set Message", "np:welcome:set", "manage", style="primary"),
                    make_button(
                        "Turn OFF" if enabled else "Turn ON",
                        "np:welcome:toggle",
                        "toggle_off" if enabled else "toggle_on",
                        style="danger" if enabled else "success",
                    ),
                ],
                [make_button("Reset Welcomed List", "np:welcome:reset", "reset", style="danger")],
                [make_button("Back", "np:auto", "back", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _toggle_welcome(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        enabled, tpl_id = self.manager._welcome_cache.get(uid, (False, None))
        if not enabled and not tpl_id:
            await self._prompt_set_auto(cq, owner_id, "welcome_set", "Welcome DM Auto-Reply")
            return
        new_state = not enabled
        await self.db.set_welcome_config(uid, enabled=new_state)
        self.manager._welcome_cache[uid] = (new_state, tpl_id)
        await self.cache.invalidate_user_cache(owner_id, ("settings", "dashboard"))
        await self._view_welcome_menu(cq, owner_id)

    async def _reset_welcome(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        await self.db.reset_welcomed_users(uid)
        self.manager._welcomed_users_cache[uid] = set()
        await self.cache.invalidate_user_cache(owner_id, ("settings", "dashboard"))
        await self._view_welcome_menu(cq, owner_id)

    async def _view_offline_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        settings = await self._get_cached_settings(owner_id, uid)
        enabled = settings["offline_enabled"]
        mode = settings["offline_mode"]
        tpl_id = settings["offline_template_id"]
        cd = settings["offline_cooldown_seconds"]
        r = RichText()
        r.line("Offline / Away DM Auto-Reply", icon="auto")
        r.line(
            f"Status: {'ON' if enabled else 'OFF'} | Mode: {mode.upper()}",
            icon="ok" if enabled else "warn",
        )
        r.line(f"Template: {tpl_id or 'None'} | Cooldown: {cd}s")
        kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Set Message", "np:offline:set", "manage", style="primary"),
                    make_button(
                        "Turn OFF" if enabled else "Turn ON",
                        "np:offline:toggle",
                        "toggle_off" if enabled else "toggle_on",
                        style="danger" if enabled else "success",
                    ),
                ],
                [
                    make_button(
                        "Switch to AUTO" if mode == "manual" else "Switch to MANUAL",
                        "np:offline:mode",
                        "mode",
                        style="primary",
                    ),
                    make_button("Set Cooldown", "np:offline:cd", "cooldown", style="primary"),
                ],
                [make_button("Back", "np:auto", "back", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _toggle_offline(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        enabled, mode, tpl_id, cd = self.manager._offline_cache.get(
            uid, (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS)
        )
        if not enabled and not tpl_id:
            await self._prompt_set_auto(cq, owner_id, "offline_set", "Offline / Away DM")
            return
        new_state = not enabled
        await self.db.set_offline_config(uid, enabled=new_state)
        self.manager._offline_cache[uid] = (new_state, mode, tpl_id, cd)
        await self.cache.invalidate_user_cache(owner_id, ("settings", "dashboard"))
        await self._view_offline_menu(cq, owner_id)

    async def _switch_offline_mode(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        enabled, mode, tpl_id, cd = self.manager._offline_cache.get(
            uid, (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS)
        )
        new_mode = "auto" if mode == "manual" else "manual"
        await self.db.set_offline_config(uid, mode=new_mode)
        self.manager._offline_cache[uid] = (enabled, new_mode, tpl_id, cd)
        await self.cache.invalidate_user_cache(owner_id, ("settings", "dashboard"))
        await self._view_offline_menu(cq, owner_id)

    async def _view_keywords_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        settings = await self._get_cached_settings(owner_id, uid)
        rules = settings["keyword_replies"]
        r = RichText()
        r.line(f"Keyword Auto-Replies ({len(rules)})", icon="auto")
        rows: list[list[InlineKeyboardButton]] = [
            [make_button("Add Keyword Rule", "np:kw:new", "create_new", style="success")]
        ]
        if not rules:
            r.line("No keyword rules configured yet.")
        else:
            for rule in rules[:10]:
                r.line(f"• \"{rule['trigger_text']}\" -> {rule['template_id']}")
                rows.append(
                    [
                        make_button(
                            f"Delete \"{rule['trigger_text'][:20]}\"",
                            f"np:kw:del:{rule['id']}",
                            "delete",
                            style="danger",
                        )
                    ]
                )
        rows.append([make_button("Back", "np:auto", "back", style="primary")])
        await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))

    async def _delete_keyword_by_id(
        self, cq: CallbackQuery, owner_id: int, row_id: int
    ) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        rules = await self.db.list_keyword_replies(uid)
        match = next((x for x in rules if int(x["id"]) == row_id), None)
        if match:
            await self.db.delete_keyword_reply(uid, match["trigger_text"])
            await self.manager.refresh_user_cache(uid)
            await self.cache.invalidate_user_cache(owner_id, ("settings", "dashboard"))
        await self._view_keywords_menu(cq, owner_id)

    # -- Schedules --

    async def _view_schedules_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        jobs = await self._get_cached_schedules(owner_id, uid)
        r = RichText()
        r.line(f"Scheduled Posts ({len(jobs)})", icon="sched")
        rows: list[list[InlineKeyboardButton]] = [
            [
                make_button("One-Time Post", "np:sched:once", "schedule_once", style="success"),
                make_button("Recurring Post", "np:sched:every", "schedule_every", style="success"),
            ]
        ]
        if not jobs:
            r.line("No active scheduled posts.")
        else:
            for j in jobs[:10]:
                timing = (
                    f"Every {j['interval_minutes']}m"
                    if j.get("interval_minutes")
                    else str(j.get("run_at", ""))[:16]
                )
                r.line(f"• Job #{j['id']} | {j['template_id']} -> {j['target_chat_id']} ({timing})")
                rows.append(
                    [make_button(f"Cancel Job #{j['id']}", f"np:sched:del:{j['id']}", "delete", style="danger")]
                )
        rows.append([make_button("Main Menu", "np:home", "home", style="primary")])
        await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))

    async def _cancel_schedule(
        self, cq: CallbackQuery, owner_id: int, job_id: int
    ) -> None:
        acc = await self._require_account(owner_id, cq=cq)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        sched_id = f"sched_{job_id}"
        if self.manager.scheduler.get_job(sched_id):
            self.manager.scheduler.remove_job(sched_id)
        await self.db.delete_scheduled_post(job_id, uid)
        await self.cache.invalidate_user_cache(owner_id, ("schedules", "dashboard"))
        await self._view_schedules_menu(cq, owner_id)

    # -- Interactive Private Text Step Router (Redis FSM) --

    async def _handle_private_text(self, _client: BotClient, message: BotMessage) -> None:
        if not message.from_user:
            return
        raw_text = (message.text or message.caption or "").strip()
        has_photo = bool(getattr(message, "photo", None))
        if not raw_text and not has_photo:
            return

        owner_id = int(message.from_user.id)

        # Owner Rule (2026-12-15): Refuse escrow deal/money commands in bot DM — group only!
        if raw_text.startswith("/"):
            cmd_head = raw_text.split(None, 1)[0].lstrip("/").split("@", 1)[0].lower()
            if cmd_head in ("deal", "trx", "pay", "rate", "vote"):
                r_dm = RichText()
                r_dm.line("গ্রুপ-অনলি নিয়ম (Group-Only Escrow)", icon="warn")
                r_dm.line("Escrow ডিল ও টাকা-পয়সার কোনো লেনদেন বটের ইনবক্স/DM-এ হয় না।")
                r_dm.line("অনুগ্রহ করে টেলিগ্রাম গ্রুপে গিয়ে `/deal` ব্যবহার করুন।")
                try:
                    await self.send_ui(message.chat.id, r_dm)
                except Exception:
                    pass
                return

        state = await self.cache.get_fsm(owner_id)
        if not state:
            return

        flow = state.get("flow")
        text = raw_text
        chat_id = message.chat.id

        try:
            if flow == "pay_proof":
                await self._step_pay_proof(owner_id, chat_id, message, state)
                return
            if flow == "agent_chat" and (message.text or message.photo or message.document):
                await self._step_agent_chat(owner_id, chat_id, message)
                return
            if not message.text:
                return
            if flow == "login_phone":
                await self._step_login_phone(owner_id, chat_id, text)
            elif flow in ("agent_prompt_set", "agent_rules_set"):
                await self._step_agent_prompt_or_rules(owner_id, chat_id, text, flow)
            elif flow == "login_otp":
                await self._step_login_otp(owner_id, chat_id, text)
            elif flow == "login_2fa":
                await self._step_login_2fa(owner_id, chat_id, text)
            elif flow == "login_session_string":
                try:
                    await message.delete()
                except Exception:
                    pass
                await self._step_login_session_string(owner_id, chat_id, text)
            elif flow == "tpl_new":
                await self._step_tpl_new(owner_id, chat_id, message)
            elif flow in ("mention_set", "welcome_set", "offline_set"):
                await self._step_set_auto(owner_id, chat_id, message, flow)
            elif flow == "offline_cd":
                await self._step_offline_cd(owner_id, chat_id, text)
            elif flow == "kw_new":
                await self._step_kw_new(owner_id, chat_id, message)
            elif flow == "sched_once":
                await self._step_sched_once(owner_id, chat_id, text)
            elif flow == "sched_every":
                await self._step_sched_every(owner_id, chat_id, text)
            elif flow == "cmp_wiz":
                await self._step_cmp_wizard(owner_id, chat_id, text, state)
        except Exception as exc:
            logger.exception("Interactive step '%s' failed for owner=%s: %s", flow, owner_id, exc)
            await self.cache.clear_fsm(owner_id)
            await self.send_ui(
                chat_id,
                RichText().line(f"Error: {exc}", icon="err"),
                self._main_menu_kb(),
            )

    # -- Login Steps (In-Bot Kurigram Temp Client) --

    async def _step_login_phone(self, owner_id: int, chat_id: int, phone: str) -> None:
        temp_client = UserClient(
            name=f"bot_auth_{uuid.uuid4().hex}",
            api_id=self.api_id,
            api_hash=self.api_hash,
            in_memory=True,
            sleep_threshold=CLIENT_SLEEP_THRESHOLD,
            device_model=CLIENT_DEVICE_MODEL,
            system_version=CLIENT_SYSTEM_VERSION,
            app_version=CLIENT_APP_VERSION,
        )
        try:
            await temp_client.connect()
            sent = await temp_client.send_code(phone)
        except (FloodWait, FloodPremiumWait) as exc:
            await temp_client.disconnect()
            await self.send_ui(
                chat_id,
                RichText().line(f"Rate limited by Telegram. Wait {exc.value}s.", icon="warn"),
                self._cancel_kb("np:acc"),
            )
            return
        except (
            PhoneNumberInvalid,
            PhoneNumberBanned,
            PhoneNumberFlood,
            BadRequest,
            RPCError,
        ) as exc:
            await temp_client.disconnect()
            await self.send_ui(
                chat_id,
                RichText().line(f"Could not send OTP: {exc}", icon="err"),
                self._cancel_kb("np:acc"),
            )
            return

        self._pending_logins[owner_id] = {
            "client": temp_client,
            "phone": phone,
            "hash": sent.phone_code_hash,
            "created_at": time.monotonic(),
        }
        await self.cache.set_fsm(owner_id, {"flow": "login_otp"})
        delivery = getattr(getattr(sent, "type", None), "name", "APP")
        r = RichText()
        r.line(f"OTP Sent! (Delivery: {delivery})", icon="ok")
        r.line("IMPORTANT: Send the OTP with SPACES between digits (e.g. 1 2 3 4 5 or 12 345).", icon="warn")
        r.line("Spaces prevent Telegram's anti-code-sharing algorithm from blocking your login code.")
        kb = InlineKeyboardMarkup(
            [
                [make_button("Resend Code", "np:acc:resend", "resend", style="primary")],
                [make_button("Cancel", "np:cancel:np:acc", "cancel", style="danger")],
            ]
        )
        await self.send_ui(chat_id, r, kb)

    async def _finalize_bot_login(
        self, owner_id: int, chat_id: int, entry: dict[str, Any]
    ) -> None:
        session_string = await entry["client"].export_session_string()
        me = await entry["client"].get_me()
        await self.db.upsert_user_session(
            telegram_user_id=me.id,
            phone_number=entry["phone"],
            username=me.username,
            session_string=session_string,
            is_active=True,
            owner_user_id=owner_id,
        )
        await self._cleanup_login(owner_id)
        await self.cache.clear_fsm(owner_id)
        await self.manager.start_client(
            me.id,
            session_string,
            notify_connected=False,
            is_new_login=True,
            source="user_sessions",
            username=me.username,
        )
        await self.cache.invalidate_user_cache(owner_id)
        r = RichText()
        r.line(f"Account Connected! (@{me.username or me.id})", icon="connected")
        r.line("Your NexaPilot workspace is ready.")
        await self.send_ui(chat_id, r, self._main_menu_kb())

    async def _step_login_otp(self, owner_id: int, chat_id: int, raw_code: str) -> None:
        entry = self._pending_logins.get(owner_id)
        if not entry:
            await self.cache.clear_fsm(owner_id)
            await self.send_ui(
                chat_id,
                RichText().line("Session expired. Start again.", icon="warn"),
                self._main_menu_kb(),
            )
            return
        code = re.sub(r"[\s\-]+", "", raw_code)
        try:
            await entry["client"].sign_in(entry["phone"], entry["hash"], code)
        except SessionPasswordNeeded:
            entry["created_at"] = time.monotonic()
            await self.cache.set_fsm(owner_id, {"flow": "login_2fa"})
            r = RichText()
            r.line("2FA Password Required", icon="lock")
            r.line("Send your Telegram Two-Step Verification password:")
            await self.send_ui(chat_id, r, self._cancel_kb("np:acc"))
            return
        except (PhoneCodeInvalid, PhoneCodeEmpty):
            await self.send_ui(
                chat_id,
                RichText().line("Invalid OTP code. Try again:", icon="err"),
                self._cancel_kb("np:acc"),
            )
            return
        except PhoneCodeExpired:
            await self._cleanup_login(owner_id)
            await self.cache.clear_fsm(owner_id)
            await self.send_ui(
                chat_id,
                RichText().line("OTP expired. Request a new code.", icon="warn"),
                self._main_menu_kb(),
            )
            return

        await self._finalize_bot_login(owner_id, chat_id, entry)

    async def _step_login_2fa(self, owner_id: int, chat_id: int, password: str) -> None:
        entry = self._pending_logins.get(owner_id)
        if not entry:
            await self.cache.clear_fsm(owner_id)
            await self.send_ui(
                chat_id,
                RichText().line("Session expired. Start again.", icon="warn"),
                self._main_menu_kb(),
            )
            return
        try:
            await entry["client"].check_password(password=password)
        except PasswordHashInvalid:
            await self.send_ui(
                chat_id,
                RichText().line("Wrong 2FA password. Try again:", icon="err"),
                self._cancel_kb("np:acc"),
            )
            return
        await self._finalize_bot_login(owner_id, chat_id, entry)

    async def _step_login_session_string(
        self, owner_id: int, chat_id: int, session_str: str
    ) -> None:
        await self.cache.clear_fsm(owner_id)
        s = session_str.strip()
        if len(s) < 50:
            await self.send_ui(
                chat_id,
                RichText().line("Invalid session_string format.", icon="err"),
                self._main_menu_kb(),
            )
            return
        temp = self.manager._build_client(f"verify_{uuid.uuid4().hex}", s)
        try:
            await temp.start()
            me = await temp.get_me()
            await temp.stop()
        except Exception as exc:
            try:
                await temp.stop()
            except Exception:
                pass
            await self.send_ui(
                chat_id,
                RichText().line(f"Invalid session_string: {exc}", icon="err"),
                self._main_menu_kb(),
            )
            return

        await self.db.insert_manual_session_for_owner(
            owner_user_id=owner_id,
            session_string=s,
            label="NexaPilot",
            telegram_user_id=me.id,
            username=me.username,
        )
        await self.manager.start_client(
            me.id,
            s,
            notify_connected=False,
            is_new_login=True,
            source="manual_sessions",
            label="NexaPilot",
            username=me.username,
        )
        await self.cache.invalidate_user_cache(owner_id)
        r = RichText()
        r.line(f"Session Connected! (@{me.username or me.id})", icon="connected")
        await self.send_ui(chat_id, r, self._main_menu_kb())

    # -- Template, Auto-Reply, Keyword, Schedule & Campaign Wizard Steps --

    async def _step_tpl_new(
        self, owner_id: int, chat_id: int, message: BotMessage
    ) -> None:
        await self.cache.clear_fsm(owner_id)
        acc = await self._require_account(owner_id, chat_id=chat_id)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        payload, entities_json = serialize_bot_entities(message.text or "", message.entities)
        if not payload:
            await self.send_ui(
                chat_id,
                RichText().line("Template text cannot be empty.", icon="err"),
                self._main_menu_kb(),
            )
            return
        tpl = await self.db.create_template(uid, payload, entities_json)
        self.manager._template_cache.setdefault(uid, {})[tpl["id"]] = tpl
        await self.cache.invalidate_user_cache(owner_id, ("templates", "dashboard"))
        cids = extract_custom_emoji_ids(entities_json)

        r = RichText()
        r.line(f"Message Saved: {tpl['id']}", icon="ok")
        r.line(f"Premium Custom Emojis Extracted: {len(cids)}", icon="spark")
        if cids:
            r.line(f"IDs: {', '.join(cids[:10])}")
        await self.send_ui(
            chat_id,
            r,
            InlineKeyboardMarkup(
                [
                    [make_button("Preview Message", f"np:tpl:prev:{tpl['id']}", "preview", style="primary")],
                    [
                        make_button("My Messages", "np:tpl", "templates", style="primary"),
                        make_button("Main Menu", "np:home", "home", style="primary"),
                    ],
                ]
            ),
        )

    async def _step_set_auto(
        self, owner_id: int, chat_id: int, message: BotMessage, flow: str
    ) -> None:
        await self.cache.clear_fsm(owner_id)
        acc = await self._require_account(owner_id, chat_id=chat_id)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        raw_txt = (message.text or "").strip()
        cand = raw_txt.upper()

        if TEMPLATE_ID_RE.match(cand):
            tpl = await self.db.get_template(uid, cand)
            if not tpl:
                await self.send_ui(
                    chat_id,
                    RichText().line(f"Template {cand} not found.", icon="err"),
                    self._main_menu_kb(),
                )
                return
        else:
            payload, entities_json = serialize_bot_entities(
                message.text or "", message.entities
            )
            tpl = await self.db.create_template(uid, payload, entities_json)
            self.manager._template_cache.setdefault(uid, {})[tpl["id"]] = tpl

        tid = tpl["id"]
        if flow == "mention_set":
            await self.db.set_mention_config(uid, enabled=True, template_id=tid)
            self.manager._mention_cache[uid] = (True, tid)
            back = "np:mention"
            label = "Mention Auto-Reply"
        elif flow == "welcome_set":
            await self.db.set_welcome_config(uid, enabled=True, template_id=tid)
            self.manager._welcome_cache[uid] = (True, tid)
            back = "np:welcome"
            label = "Welcome DM Auto-Reply"
        else:
            _, cur_mode, _, cur_cd = self.manager._offline_cache.get(
                uid, (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS)
            )
            await self.db.set_offline_config(uid, enabled=True, template_id=tid)
            self.manager._offline_cache[uid] = (True, cur_mode, tid, cur_cd)
            back = "np:offline"
            label = "Offline / Away DM"

        await self.cache.invalidate_user_cache(owner_id, ("settings", "templates", "dashboard"))
        r = RichText()
        r.line(f"{label} ENABLED!", icon="ok")
        r.line(
            f"Template: {tid} | Custom Emojis: {count_custom_emojis(tpl.get('entities_json'))}",
            icon="spark",
        )
        await self.send_ui(
            chat_id,
            r,
            InlineKeyboardMarkup(
                [
                    [make_button("Back", back, "back", style="primary")],
                    [make_button("Main Menu", "np:home", "home", style="primary")],
                ]
            ),
        )

    async def _step_offline_cd(self, owner_id: int, chat_id: int, text: str) -> None:
        await self.cache.clear_fsm(owner_id)
        acc = await self._require_account(owner_id, chat_id=chat_id)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        try:
            sec = int(text)
            if not (MIN_OFFLINE_COOLDOWN_SECONDS <= sec <= MAX_OFFLINE_COOLDOWN_SECONDS):
                raise ValueError
        except ValueError:
            await self.send_ui(
                chat_id,
                RichText().line(
                    f"Must be {MIN_OFFLINE_COOLDOWN_SECONDS}–{MAX_OFFLINE_COOLDOWN_SECONDS} seconds.",
                    icon="err",
                ),
                self._main_menu_kb(),
            )
            return
        enabled, mode, tpl_id, _ = self.manager._offline_cache.get(
            uid, (False, "manual", None, DEFAULT_OFFLINE_COOLDOWN_SECONDS)
        )
        await self.db.set_offline_config(uid, cooldown_seconds=sec)
        self.manager._offline_cache[uid] = (enabled, mode, tpl_id, sec)
        await self.cache.invalidate_user_cache(owner_id, ("settings", "dashboard"))
        await self.send_ui(
            chat_id,
            RichText().line(f"Offline cooldown set to {sec}s.", icon="ok"),
            InlineKeyboardMarkup([[make_button("Offline Menu", "np:offline", "back", style="primary")]]),
        )

    async def _step_kw_new(
        self, owner_id: int, chat_id: int, message: BotMessage
    ) -> None:
        await self.cache.clear_fsm(owner_id)
        acc = await self._require_account(owner_id, chat_id=chat_id)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        full = message.text or ""
        if "|" not in full:
            await self.send_ui(
                chat_id,
                RichText().line("Use format: keyword | TEMPLATE_ID or text", icon="err"),
                self._main_menu_kb(),
            )
            return
        pipe_idx = full.find("|")
        trigger = full[:pipe_idx].strip()
        reply_start = pipe_idx + 1
        while reply_start < len(full) and full[reply_start] in (" ", "\t", "\n"):
            reply_start += 1
        reply_raw = full[reply_start:].strip()
        if not trigger or not reply_raw:
            await self.send_ui(
                chat_id,
                RichText().line("Both keyword and reply are required.", icon="err"),
                self._main_menu_kb(),
            )
            return

        cand = reply_raw.upper()
        if TEMPLATE_ID_RE.match(cand):
            tpl = await self.db.get_template(uid, cand)
            if not tpl:
                await self.send_ui(
                    chat_id,
                    RichText().line(f"Template {cand} not found.", icon="err"),
                    self._main_menu_kb(),
                )
                return
            tid = tpl["id"]
        else:
            prefix_u16 = utf16_len(full[:reply_start])
            _, all_ents = serialize_bot_entities(full, message.entities)
            shifted: list[dict[str, Any]] = []
            reply_u16 = utf16_len(reply_raw)
            for e in all_ents:
                off = e["offset"] - prefix_u16
                ln = e["length"]
                if off + ln <= 0:
                    continue
                if off < 0:
                    ln += off
                    off = 0
                if off >= reply_u16:
                    continue
                ln = min(ln, reply_u16 - off)
                if ln > 0:
                    shifted.append({**e, "offset": off, "length": ln})
            tpl = await self.db.create_template(uid, reply_raw, shifted)
            self.manager._template_cache.setdefault(uid, {})[tpl["id"]] = tpl
            tid = tpl["id"]

        await self.db.upsert_keyword_reply(uid, trigger, tid)
        await self.manager.refresh_user_cache(uid)
        await self.cache.invalidate_user_cache(owner_id, ("settings", "templates", "dashboard"))
        await self.send_ui(
            chat_id,
            RichText().line(f"Keyword rule saved: \"{trigger}\" -> {tid}", icon="ok"),
            InlineKeyboardMarkup([[make_button("Keyword Rules", "np:kw", "keywords", style="primary")]]),
        )

    async def _step_sched_once(self, owner_id: int, chat_id: int, text: str) -> None:
        await self.cache.clear_fsm(owner_id)
        acc = await self._require_account(owner_id, chat_id=chat_id)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        parts = text.split()
        if len(parts) != 4:
            await self.send_ui(
                chat_id,
                RichText().line("Format: TEMPLATE_ID CHAT_ID YYYY-MM-DD HH:MM", icon="err"),
                self._main_menu_kb(),
            )
            return
        tpl_id = parts[0].upper()
        target_chat = int(parts[1])
        run_dt = datetime.strptime(f"{parts[2]} {parts[3]}", "%Y-%m-%d %H:%M").replace(
            tzinfo=self.manager.tz
        )
        if run_dt <= datetime.now(self.manager.tz):
            await self.send_ui(
                chat_id,
                RichText().line("Scheduled time must be in the future.", icon="err"),
                self._main_menu_kb(),
            )
            return
        if not await self.db.get_template(uid, tpl_id):
            await self.send_ui(
                chat_id,
                RichText().line(f"Template {tpl_id} not found.", icon="err"),
                self._main_menu_kb(),
            )
            return
        row = await self.db.create_scheduled_post(uid, tpl_id, target_chat, run_at=run_dt)
        self.manager._register_onetime_job(int(row["id"]), uid, tpl_id, target_chat, run_dt)
        await self.cache.invalidate_user_cache(owner_id, ("schedules", "dashboard"))
        await self.send_ui(
            chat_id,
            RichText().line(
                f"Scheduled Job #{row['id']} for {run_dt.strftime('%Y-%m-%d %H:%M %Z')}",
                icon="ok",
            ),
            InlineKeyboardMarkup([[make_button("Schedules", "np:sched", "schedules", style="primary")]]),
        )

    async def _step_sched_every(self, owner_id: int, chat_id: int, text: str) -> None:
        await self.cache.clear_fsm(owner_id)
        acc = await self._require_account(owner_id, chat_id=chat_id)
        if not acc:
            return
        uid = int(acc["telegram_user_id"])
        parts = text.split()
        if len(parts) != 3:
            await self.send_ui(
                chat_id,
                RichText().line("Format: TEMPLATE_ID CHAT_ID MINUTES", icon="err"),
                self._main_menu_kb(),
            )
            return
        tpl_id = parts[0].upper()
        target_chat = int(parts[1])
        mins = int(parts[2])
        if mins < 1 or not await self.db.get_template(uid, tpl_id):
            await self.send_ui(
                chat_id,
                RichText().line("Invalid template or minutes (< 1).", icon="err"),
                self._main_menu_kb(),
            )
            return
        row = await self.db.create_scheduled_post(
            uid, tpl_id, target_chat, interval_minutes=mins
        )
        self.manager._register_interval_job(int(row["id"]), uid, tpl_id, target_chat, mins)
        await self.cache.invalidate_user_cache(owner_id, ("schedules", "dashboard"))
        await self.send_ui(
            chat_id,
            RichText().line(f"Recurring Job #{row['id']} set (every {mins} min).", icon="ok"),
            InlineKeyboardMarkup([[make_button("Schedules", "np:sched", "schedules", style="primary")]]),
        )

    async def _step_cmp_wizard(
        self, owner_id: int, chat_id: int, answer: str, st: dict[str, Any]
    ) -> None:
        acc = await self._require_account(owner_id, chat_id=chat_id)
        if not acc:
            await self.cache.clear_fsm(owner_id)
            return
        uid = int(acc["telegram_user_id"])
        step = st["step"]
        data = st["data"]

        if step == "name":
            data["name"] = answer[:60]
            st["step"] = "template_id"
            await self.cache.set_fsm(owner_id, st)
            tpls = await self._get_cached_templates(owner_id, uid)
            r = RichText().line("Step 2/6 — Send the Template ID:", icon="cmp")
            for t in tpls[:8]:
                r.line(f"• {t['id']} — {t['text'].replace(chr(10), ' ')[:36]}")
            await self.send_ui(chat_id, r, self._cancel_kb("np:cmp"))
            return

        if step == "template_id":
            tid = answer.upper()
            if not await self.db.get_template(uid, tid):
                await self.send_ui(
                    chat_id,
                    RichText().line(f"Template {tid} not found. Try again:", icon="err"),
                    self._cancel_kb("np:cmp"),
                )
                return
            data["template_id"] = tid
            st["step"] = "mode_wait"
            await self.cache.set_fsm(owner_id, st)
            r = RichText().line("Step 3/6 — Choose Target Group Mode:", icon="cmp")
            kb = InlineKeyboardMarkup(
                [
                    [make_button("Buy & Sell Groups (Auto)", "np:cmp:mode:buysell", "campaigns", style="primary")],
                    [make_button("Specific Telegram Folder", "np:cmp:mode:folder", "folder", style="primary")],
                    [make_button("Custom Keywords", "np:cmp:mode:keywords", "keywords", style="primary")],
                    [make_button("Folder + Buy & Sell", "np:cmp:mode:folder_buysell", "groups", style="primary")],
                    [make_button("Cancel", "np:cancel:np:cmp", "cancel", style="danger")],
                ]
            )
            await self.send_ui(chat_id, r, kb)
            return

        if step == "keywords":
            kws = [k.strip().lower() for k in answer.split(",") if k.strip()]
            if not kws:
                await self.send_ui(
                    chat_id,
                    RichText().line("Enter at least 1 keyword:", icon="err"),
                    self._cancel_kb("np:cmp"),
                )
                return
            data["keywords"] = kws
            st["step"] = "max_groups"
            await self.cache.set_fsm(owner_id, st)
            await self.send_ui(
                chat_id,
                RichText().line(
                    "Step 4/6 — Max group limit (e.g. 20, or 0 for unlimited):", icon="cmp"
                ),
                self._cancel_kb("np:cmp"),
            )
            return

        if step == "max_groups":
            max_g = int(answer)
            if max_g < 0:
                raise ValueError("Max groups must be >= 0")
            data["max_groups"] = max_g
            st["step"] = "delay_seconds"
            await self.cache.set_fsm(owner_id, st)
            await self.send_ui(
                chat_id,
                RichText().line(
                    f"Step 5/6 — Delay between groups in seconds ({MIN_CAMPAIGN_DELAY_SECONDS}–{MAX_CAMPAIGN_DELAY_SECONDS}):",
                    icon="cmp",
                ),
                self._cancel_kb("np:cmp"),
            )
            return

        if step == "delay_seconds":
            delay_s = int(answer)
            if not (MIN_CAMPAIGN_DELAY_SECONDS <= delay_s <= MAX_CAMPAIGN_DELAY_SECONDS):
                raise ValueError(
                    f"Delay must be {MIN_CAMPAIGN_DELAY_SECONDS}–{MAX_CAMPAIGN_DELAY_SECONDS}s"
                )
            data["delay_seconds"] = delay_s
            st["step"] = "repeat_interval_minutes"
            await self.cache.set_fsm(owner_id, st)
            await self.send_ui(
                chat_id,
                RichText().line(
                    "Step 6/6 — Repeat interval in minutes (e.g. 60, or 0 for one-time):",
                    icon="cmp",
                ),
                self._cancel_kb("np:cmp"),
            )
            return

        if step == "repeat_interval_minutes":
            rep_m = int(answer)
            if rep_m < 0:
                raise ValueError("Repeat minutes must be >= 0")
            data["repeat_interval_minutes"] = rep_m
            await self.cache.clear_fsm(owner_id)

            uclient = self.manager.active_clients.get(uid)
            matched = (
                await self.manager._discover_groups(
                    uclient,
                    data["target_mode"],
                    data.get("folder_name"),
                    data.get("keywords"),
                    data["max_groups"],
                )
                if uclient
                else []
            )
            cmp = await self.db.create_campaign(
                telegram_user_id=uid,
                name=data["name"],
                template_id=data["template_id"],
                target_mode=data["target_mode"],
                folder_name=data.get("folder_name"),
                keywords=data.get("keywords") or [],
                max_groups=data["max_groups"],
                delay_seconds=data["delay_seconds"],
                repeat_interval_minutes=data["repeat_interval_minutes"],
                target_groups=matched,
            )
            await self.cache.invalidate_user_cache(owner_id, ("campaigns", "dashboard"))
            r = RichText()
            r.line(f"Auto Post Created: {cmp['id']}", icon="ok")
            r.line(f"Name: {cmp['name']} | Matched Groups: {len(matched)}")
            kb = InlineKeyboardMarkup(
                [
                    [make_button("Start Auto Post", f"np:cmp:start:{cmp['id']}", "launch_resume", style="success")],
                    [make_button("Manage Auto Post", f"np:cmp:view:{cmp['id']}", "manage", style="primary")],
                ]
            )
            await self.send_ui(chat_id, r, kb)

    # -----------------------------------------------------------------------
    # Refer & Earn, Upgrade Plans, Multi-Method Payments & Admin Approvals
    # -----------------------------------------------------------------------

    async def _view_referral_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        ent = await get_user_entitlement(self.db, self.cache, owner_id)
        ref_count = int(ent["referral_count"])
        rewards = int(ent["referral_rewards_claimed"])
        ref_link = (
            f"https://t.me/{self.bot_username}?start=ref_{owner_id}"
            if self.bot_username
            else f"ref_{owner_id}"
        )
        share_text = quote(
            f"Automate your Telegram groups & campaigns with NexaPilot! Join with my invite link: {ref_link}"
        )
        share_url = f"https://t.me/share/url?url={quote(ref_link)}&text={share_text}"

        r = RichText()
        r.line("Refer & Earn Free Premium", icon="referral")
        r.line("==========================")
        r.line(
            f"Invite {REFERRALS_REQUIRED} verified friends to earn +{REFERRAL_REWARD_DAYS} Days of {REFERRAL_REWARD_PLAN.title()}!",
            icon="gift",
        )
        r.line(f"Verified Referrals: {ref_count} | Rewards Claimed: {rewards}", icon="stat")
        r.line(f"Progress: {build_progress_bar(ref_count, REFERRALS_REQUIRED)}", icon="fire")
        r.line("")
        r.line("Your Personal Invite Link:")
        r.line(ref_link)

        kb = InlineKeyboardMarkup(
            [
                [make_button("Share Referral Link", url=share_url, emoji_key="share_ref", style="primary")],
                [make_button("Upgrade / Plans", "np:plans", "upgrade", style="success")],
                [make_button("Main Menu", "np:home", "home", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _view_plans_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        ent = await get_user_entitlement(self.db, self.cache, owner_id)
        prem = get_plan_config("premium")
        ultra = get_plan_config("ultra")

        r = RichText()
        r.line("NexaPilot Plans & Pricing", icon="premium")
        r.line("==========================")
        r.line(f"Current Plan: {ent['plan_name']} ({ent['remaining_text']})", icon="timer")
        r.line("")
        r.line(
            f"Premium — ৳{prem['price_bdt']} / ${prem['price_usd']} ({prem['duration_days']} days)",
            icon="premium",
        )
        r.line(
            f"• {prem['max_accounts']} Account | {prem['max_templates']} Templates | {prem['max_campaigns']} Campaigns"
        )
        r.line("• Unlocks Scheduled Posts (One-Time & Recurring)")
        r.line("")
        r.line(
            f"Ultra Premium — ৳{ultra['price_bdt']} / ${ultra['price_usd']} ({ultra['duration_days']} days)",
            icon="ultra",
        )
        r.line(
            f"• {ultra['max_accounts']} Accounts | {ultra['max_templates']} Templates | {ultra['max_campaigns']} Campaigns"
        )
        r.line("• 100% Unlocked: Full Auto-Replies Suite + Schedules + All Features")

        kb = InlineKeyboardMarkup(
            [
                [make_button(f"Choose Premium (৳{prem['price_bdt']} / ${prem['price_usd']})", "np:pay:plan:premium", "upgrade", style="success")],
                [make_button(f"Choose Ultra (৳{ultra['price_bdt']} / ${ultra['price_usd']})", "np:pay:plan:ultra", "ultra", style="success")],
                [make_button("Refer & Earn Free Days", "np:ref", "referral", style="primary")],
                [make_button("Main Menu", "np:home", "home", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _view_payment_methods(
        self, cq: CallbackQuery, owner_id: int, plan_key: str
    ) -> None:
        if plan_key not in ("premium", "ultra"):
            await self._view_plans_menu(cq, owner_id)
            return
        cfg = get_plan_config(plan_key)
        methods = get_configured_payment_methods()

        r = RichText()
        r.line(f"Select Payment Method — {cfg['name']}", icon="payment")
        r.line(f"Price: ৳{cfg['price_bdt']} BDT / ${cfg['price_usd']} USD ({cfg['duration_days']} days)", icon="timer")

        rows: list[list[InlineKeyboardButton]] = []
        if not methods:
            r.line("No payment methods are configured on this server yet.", icon="warn")
            r.line("Please contact the administrator.")
        else:
            r.line("Choose your preferred payment method below:")
            for m in methods:
                rows.append(
                    [
                        make_button(
                            m["label"],
                            f"np:pay:method:{plan_key}:{m['key']}",
                            m["emoji_key"],
                            style="primary",
                        )
                    ]
                )

        rows.append([make_button("Back to Plans", "np:plans", "back", style="primary")])
        await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))

    async def _view_payment_instructions(
        self, cq: CallbackQuery, owner_id: int, plan_key: str, method_key: str
    ) -> None:
        cfg = get_plan_config(plan_key)
        method = get_payment_method(method_key)
        if plan_key not in ("premium", "ultra") or not method:
            await self._view_plans_menu(cq, owner_id)
            return

        amount = (
            f"৳{cfg['price_bdt']} BDT"
            if method["currency"] == "BDT"
            else f"${cfg['price_usd']} USD"
        )
        r = RichText()
        r.line(f"Payment Instructions — {method['label']}", icon="payment")
        r.line("====================================")
        r.line(f"Plan: {cfg['name']} ({cfg['duration_days']} days)", icon="premium" if plan_key == "premium" else "ultra")
        r.line(f"Amount to Pay: {amount}", icon="fire")
        r.line("")
        r.line("Send payment to:")
        r.line(method["details"])
        r.line("")
        r.line("After paying, tap 'Submit Payment Proof' and send your Transaction ID / Hash (or screenshot + TrxID).", icon="ok")

        kb = InlineKeyboardMarkup(
            [
                [make_button("Submit Payment Proof", f"np:pay:submit:{plan_key}:{method_key}", "submit_proof", style="success")],
                [
                    make_button("Change Method", f"np:pay:plan:{plan_key}", "back", style="primary"),
                    make_button("Cancel", "np:plans", "cancel", style="danger"),
                ],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _start_payment_proof_step(
        self, cq: CallbackQuery, owner_id: int, plan_key: str, method_key: str
    ) -> None:
        method = get_payment_method(method_key)
        if plan_key not in ("premium", "ultra") or not method:
            await self._view_plans_menu(cq, owner_id)
            return
        await self.cache.set_fsm(
            owner_id,
            {"flow": "pay_proof", "plan": plan_key, "method": method_key},
        )
        r = RichText()
        r.line("Submit Payment Proof", icon="payment")
        r.line(f"Method: {method['label']} | Plan: {plan_key.title()}")
        r.line("Send your Transaction ID / Tx Hash now.")
        r.line("(You may also send a payment screenshot with the TrxID in the caption.)")
        await self.edit_ui(cq, r, self._cancel_kb("np:plans"))

    async def _step_pay_proof(
        self,
        owner_id: int,
        chat_id: int,
        message: BotMessage,
        state: dict[str, Any],
    ) -> None:
        await self.cache.clear_fsm(owner_id)
        plan_key = str(state.get("plan", "premium"))
        method_key = str(state.get("method", "bkash"))
        cfg = get_plan_config(plan_key)
        method = get_payment_method(method_key)
        if not method:
            await self.send_ui(
                chat_id,
                RichText().line("Payment method is no longer available.", icon="err"),
                self._main_menu_kb(),
            )
            return

        trx_id = (message.text or message.caption or "").strip()
        proof_file_id: str | None = None
        if getattr(message, "photo", None):
            proof_file_id = str(getattr(message.photo, "file_id", "") or "") or None
        if not trx_id and proof_file_id:
            trx_id = "SCREENSHOT_ATTACHED"
        if not trx_id:
            await self.send_ui(
                chat_id,
                RichText().line("Please provide a Transaction ID or screenshot.", icon="err"),
                self._main_menu_kb(),
            )
            return

        amount_display = (
            f"৳{cfg['price_bdt']} BDT"
            if method["currency"] == "BDT"
            else f"${cfg['price_usd']} USD"
        )
        pay_row = await self.db.create_payment_request(
            user_id=owner_id,
            plan_type=plan_key,
            duration_days=int(cfg["duration_days"]),
            payment_method=method_key,
            amount_display=amount_display,
            trx_id=trx_id[:200],
            proof_file_id=proof_file_id,
        )

        # Notify user
        r_user = RichText()
        r_user.line(f"Payment Proof Submitted ({pay_row['id']})", icon="pending")
        r_user.line(f"Plan: {cfg['name']} ({cfg['duration_days']} days) | Amount: {amount_display}")
        r_user.line(f"Method: {method['label']} | TrxID: {trx_id[:80]}")
        r_user.line("An admin will review and activate your plan shortly!", icon="ok")
        await self.send_ui(
            chat_id,
            r_user,
            InlineKeyboardMarkup([[make_button("Main Menu", "np:home", "home", style="primary")]]),
        )

        # Notify all configured admins with Approve / Reject inline buttons
        uname = getattr(message.from_user, "username", None)
        fname = getattr(message.from_user, "first_name", "") or ""
        r_adm = RichText()
        r_adm.line(f"New Payment Request — {pay_row['id']}", icon="payment")
        r_adm.line("================================")
        r_adm.line(f"User: {fname} (@{uname or 'none'}) [{owner_id}]", icon="acc")
        r_adm.line(f"Plan: {cfg['name']} ({cfg['duration_days']} days)", icon="premium" if plan_key == "premium" else "ultra")
        r_adm.line(f"Method: {method['label']} | Amount: {amount_display}")
        r_adm.line(f"TrxID / Proof: {trx_id[:160]}")
        adm_kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Approve Payment", f"np:admin:approve:{pay_row['id']}", "approve", style="success"),
                    make_button("Reject Payment", f"np:admin:reject:{pay_row['id']}", "reject", style="danger"),
                ]
            ]
        )
        from dynamic_config import get_all_admin_ids

        all_admins = await get_all_admin_ids(self.db, self.cache)
        for admin_id in all_admins:
            try:
                if proof_file_id:
                    await self.client.send_photo(chat_id=admin_id, photo=proof_file_id)
                await self.send_ui(admin_id, r_adm, adm_kb)
            except Exception as exc:
                logger.warning("Failed to notify admin %s for payment %s: %s", admin_id, pay_row["id"], exc)

    async def _handle_admin_payment_decision(
        self,
        cq: CallbackQuery,
        admin_id: int,
        pay_id: str,
        *,
        approve: bool,
    ) -> None:
        from dynamic_config import is_admin_user

        if not await is_admin_user(self.db, self.cache, admin_id):
            return
        pay = await self.db.get_payment_request(pay_id)
        if not pay:
            await self.edit_ui(cq, RichText().line(f"Payment {pay_id} not found.", icon="err"))
            return
        if pay.get("status") != "pending":
            await self.edit_ui(
                cq,
                RichText().line(
                    f"Payment {pay_id} was already {str(pay.get('status')).upper()}.",
                    icon="warn",
                ),
            )
            return

        target_user_id = int(pay["user_id"])
        now_iso = datetime.now(self.manager.tz).isoformat()

        if approve:
            await self.db.update_payment_request(
                pay_id,
                {"status": "approved", "reviewed_by": admin_id, "reviewed_at": now_iso},
            )
            ent = await grant_or_extend_plan(
                self.db,
                self.cache,
                target_user_id,
                str(pay["plan_type"]),
                int(pay["duration_days"]),
            )
            r_adm = RichText()
            r_adm.line(f"APPROVED — {pay_id}", icon="approved")
            r_adm.line(f"User: {target_user_id} | Plan: {ent['plan_name']} (+{pay['duration_days']}d)")
            r_adm.line(f"New Time Left: {ent['remaining_text']}", icon="timer")
            await self.edit_ui(cq, r_adm)

            r_usr = RichText()
            r_usr.line(f"Payment Approved! ({pay_id})", icon="approved")
            r_usr.line(f"Your {ent['plan_name']} plan is now LIVE!", icon="fire")
            r_usr.line(f"Time Left: {ent['remaining_text']}", icon="timer")
            try:
                await self.send_ui(
                    target_user_id,
                    r_usr,
                    InlineKeyboardMarkup([[make_button("Open Dashboard", "np:home", "home", style="success")]]),
                )
            except Exception as exc:
                logger.warning("Could not notify user %s of payment approval: %s", target_user_id, exc)
        else:
            await self.db.update_payment_request(
                pay_id,
                {"status": "rejected", "reviewed_by": admin_id, "reviewed_at": now_iso},
            )
            r_adm = RichText()
            r_adm.line(f"REJECTED — {pay_id}", icon="rejected")
            r_adm.line(f"User: {target_user_id} | TrxID: {pay.get('trx_id')}")
            await self.edit_ui(cq, r_adm)

            r_usr = RichText()
            r_usr.line(f"Payment Rejected ({pay_id})", icon="rejected")
            r_usr.line("Your payment proof could not be verified. Please double-check and try again or contact support.", icon="warn")
            try:
                await self.send_ui(
                    target_user_id,
                    r_usr,
                    InlineKeyboardMarkup(
                        [
                            [make_button("Try Again", "np:plans", "upgrade", style="primary")],
                            [make_button("Main Menu", "np:home", "home", style="primary")],
                        ]
                    ),
                )
            except Exception as exc:
                logger.warning("Could not notify user %s of payment rejection: %s", target_user_id, exc)

    # =========================================================================
    # Autonomous AI Agent Bot Interface (100% send_ui / edit_ui + Colored Buttons)
    # =========================================================================

    async def _view_agent_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        if self.agent_engine is None:
            r = RichText()
            r.line("AI Agent Engine is currently unavailable.", icon="warn")
            await self.edit_ui(cq, r, InlineKeyboardMarkup([[make_button("Main Menu", "np:home", "home", style="primary")]]))
            return

        ent = await get_user_entitlement(self.db, self.cache, owner_id)
        cfg = await self.agent_engine.get_config(owner_id)
        enabled = bool(cfg.get("enabled"))
        auto_on = bool(cfg.get("auto_reply_enabled"))
        is_active = bool(ent.get("is_active"))
        can_task = bool(ent.get("can_use_agent_task"))
        can_auto = bool(ent.get("can_use_agent_autonomous"))
        eff_plan = str(ent.get("effective_plan") or "none").lower()

        r = RichText()
        r.line(f"NexaPilot AI Agent — {cfg.get('agent_name') or 'Nexa Agent'}", icon="ai_agent")
        r.line("==================================")
        r.line(f"Master Switch: {'ENABLED' if enabled else 'DISABLED'}", icon="ok" if enabled else "disconnected")
        r.line(
            f"Autonomous Incoming Reply: {'ON' if auto_on else 'OFF'}"
            + ("" if can_auto else " (Ultra Required)"),
            icon="ai_brain",
        )
        r.line(
            f"Tone: {cfg.get('tone_style', 'professional')} | Lang: {cfg.get('response_language', 'auto')} | Voice: {'ON' if cfg.get('voice_reply_enabled') else 'OFF'}",
            icon="ai_voice",
        )
        if not is_active:
            r.line("Free Helper & Demo Chat Mode — chat freely or claim your 7-day Trial to run Auto Posts!", icon="spark")
        elif eff_plan == "trial":
            r.line("7-Day Free Trial Active — ask your Agent to post to your groups anytime!", icon="ok")

        talk_label = (
            "Talk to Agent (Free Demo & Helper)"
            if not is_active
            else ("Talk to Agent (Trial)" if eff_plan == "trial" else "Talk to Agent")
        )

        rows: list[list[InlineKeyboardButton]] = [
            [
                make_button(
                    talk_label,
                    "np:agent:chat",
                    "ai_chat",
                    style="success",
                )
            ],
            [
                make_button(
                    f"Master: {'ON' if enabled else 'OFF'}",
                    "np:agent:toggle:enabled",
                    "ai_perm_on" if enabled else "ai_perm_off",
                    style="success" if enabled else "danger",
                ),
                make_button(
                    f"Auto-Reply: {'ON' if auto_on else 'OFF'}",
                    "np:agent:toggle:auto",
                    "ai_perm_on" if auto_on else "ai_perm_off",
                    style="success" if auto_on else "danger",
                ),
            ],
            [
                make_button("Permissions", "np:agent:perms", "ai_perms", style="primary"),
                make_button("Prompt & Rules", "np:agent:prompt", "ai_prompt", style="primary"),
            ],
            [
                make_button("Scheduled Jobs", "np:agent:jobs", "schedules", style="primary"),
                make_button("Action Logs", "np:agent:logs", "ai_logs", style="primary"),
            ],
            [
                make_button("Main Menu", "np:home", "home", style="primary"),
            ],
        ]
        await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))

    async def _toggle_agent_flag(self, cq: CallbackQuery, owner_id: int, flag: str) -> None:
        if self.agent_engine is None:
            return
        ent = await get_user_entitlement(self.db, self.cache, owner_id)
        cfg = await self.agent_engine.get_config(owner_id)
        new_val = not bool(cfg.get(flag))
        if flag == "auto_reply_enabled" and new_val and not ent.get("can_use_agent_autonomous"):
            await self._show_upgrade_wall(cq, owner_id, "Autonomous Incoming AI Agent", "ultra")
            return
        await self.agent_engine.save_config(owner_id, {flag: new_val})
        await self._view_agent_menu(cq, owner_id)

    async def _view_agent_perms(self, cq: CallbackQuery, owner_id: int) -> None:
        if self.agent_engine is None:
            return
        from agent_engine import AGENT_PERMISSION_META

        cfg = await self.agent_engine.get_config(owner_id)
        r = RichText()
        r.line("AI Agent Security Permissions", icon="ai_shield")
        r.line("==================================")
        r.line("Tap any permission below to toggle ON (Green) or OFF (Red).")
        r.line("Every tool enforces these flags strictly on the server.", icon="lock")

        rows: list[list[InlineKeyboardButton]] = []
        for meta in AGENT_PERMISSION_META:
            key = meta["key"]
            is_on = bool(cfg.get(key))
            rows.append(
                [
                    make_button(
                        f"{meta['label']}: {'ON' if is_on else 'OFF'}",
                        f"np:agent:perm:{key}",
                        "ai_perm_on" if is_on else "ai_perm_off",
                        style="success" if is_on else "danger",
                    )
                ]
            )
        rows.append(
            [
                make_button("Back to AI Agent", "np:agent", "back", style="primary"),
                make_button("Main Menu", "np:home", "home", style="primary"),
            ]
        )
        await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))

    async def _toggle_agent_perm(self, cq: CallbackQuery, owner_id: int, perm_key: str) -> None:
        if self.agent_engine is None:
            return
        from agent_engine import PERMISSION_KEYS

        if perm_key not in PERMISSION_KEYS:
            return
        cfg = await self.agent_engine.get_config(owner_id)
        await self.agent_engine.save_config(owner_id, {perm_key: not bool(cfg.get(perm_key))})
        await self._view_agent_perms(cq, owner_id)

    async def _view_agent_prompt_menu(self, cq: CallbackQuery, owner_id: int) -> None:
        if self.agent_engine is None:
            return
        cfg = await self.agent_engine.get_config(owner_id)
        sp = (cfg.get("system_prompt") or "").strip()
        cr = (cfg.get("custom_rules") or "").strip()

        r = RichText()
        r.line("AI Agent Persona & Custom Rules", icon="ai_brain")
        r.line("==================================")
        r.line(f"System Prompt ({len(sp)}/3000 chars):", icon="ai_brain")
        r.line(sp[:350] + ("..." if len(sp) > 350 else "") if sp else "(Not set yet)")
        r.line("")
        r.line(f"Custom Rules ({len(cr)}/3000 chars):", icon="ai_rules")
        r.line(cr[:350] + ("..." if len(cr) > 350 else "") if cr else "(Not set yet)")

        rows: list[list[InlineKeyboardButton]] = [
            [
                make_button("Edit System Prompt", "np:agent:set:prompt", "ai_prompt", style="primary"),
                make_button("Edit Custom Rules", "np:agent:set:rules", "ai_prompt", style="primary"),
            ]
        ]
        mini_url = get_mini_app_url()
        if mini_url:
            rows.append(
                [
                    make_button(
                        "Open Rich Editor in Mini App",
                        emoji_key="webapp",
                        style="success",
                        web_app=WebAppInfo(url=mini_url),
                    )
                ]
            )
        rows.append(
            [
                make_button("Back to AI Agent", "np:agent", "back", style="primary"),
                make_button("Main Menu", "np:home", "home", style="primary"),
            ]
        )
        await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))

    async def _start_agent_text_edit(self, cq: CallbackQuery, owner_id: int, flow: str) -> None:
        await self.cache.set_fsm(owner_id, {"flow": flow})
        label = "System Prompt (Persona & Behavior)" if flow == "agent_prompt_set" else "Custom Rules & FAQ"
        r = RichText()
        r.line(f"Update {label}", icon="ai_brain" if flow == "agent_prompt_set" else "ai_rules")
        r.line("Send your new text below (up to 3000 characters), or tap Cancel.")
        await self.edit_ui(cq, r, self._cancel_kb("np:agent:prompt"))

    async def _step_agent_prompt_or_rules(
        self, owner_id: int, chat_id: int, text: str, flow: str
    ) -> None:
        await self.cache.clear_fsm(owner_id)
        if self.agent_engine is None:
            return
        field = "system_prompt" if flow == "agent_prompt_set" else "custom_rules"
        await self.agent_engine.save_config(owner_id, {field: text[:3000]})
        r = RichText()
        r.line("AI Agent configuration updated!", icon="ai_task_done")
        r.line(f"Saved {len(text[:3000])}/3000 characters to {field}.")
        kb = InlineKeyboardMarkup(
            [
                [make_button("Prompt & Rules", "np:agent:prompt", "ai_prompt", style="primary")],
                [make_button("AI Agent Menu", "np:agent", "ai_agent", style="primary")],
            ]
        )
        await self.send_ui(chat_id, r, kb)

    async def _start_agent_chat(self, cq: CallbackQuery, owner_id: int) -> None:
        ent = await get_user_entitlement(self.db, self.cache, owner_id)
        if ent.get("is_banned"):
            return
        await self.cache.set_fsm(owner_id, {"flow": "agent_chat"}, ttl=1800)
        is_active = bool(ent.get("is_active"))
        r = RichText()
        r.line(
            "AI Agent Chat Mode Active" if is_active else "AI Agent Demo & Helper Chat",
            icon="ai_agent",
        )
        r.line("==================================")
        if is_active:
            r.line("Type anything in Bangla, Banglish, or English (e.g. 'গ্রুপে পোস্ট করতে চাই', check health, or manage Auto Posts).")
        else:
            r.line("Ask any question about NexaPilot, plans, or how Auto Post works! Claim your 7-day Free Trial anytime to unlock group posting.")
        r.line("Tap Exit Agent Chat anytime to return to the menu.", icon="ai_shield")
        kb = InlineKeyboardMarkup(
            [[make_button("Exit Agent Chat", "np:agent:exit", "ai_exit", style="danger")]]
        )
        await self.edit_ui(cq, r, kb)

    @staticmethod
    def _clean_agent_markdown(raw: str) -> str:
        """Strip raw markdown tokens (**, __, ```, `) so ParseMode.DISABLED send_ui renders cleanly without breaking UTF-16 emoji offsets."""
        if not raw:
            return ""
        s = raw.replace("\r\n", "\n")
        # Convert fenced code blocks ```lang\n...\n``` into clean text blocks
        s = re.sub(r"```[a-zA-Z0-9_-]*\n?", "", s)
        s = s.replace("```", "")
        # Remove bold/italic wrappers while keeping inner text intact
        s = re.sub(r"\*\*(.+?)\*\*", r"\1", s, flags=re.DOTALL)
        s = re.sub(r"__(.+?)__", r"\1", s, flags=re.DOTALL)
        # Remove inline single-backtick wrappers
        s = re.sub(r"`([^`\n]+)`", r"\1", s)
        # Clean markdown headings like "### Title"
        s = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", s)
        return s.strip()

    async def _step_agent_chat(self, owner_id: int, chat_id: int, message: BotMessage) -> None:
        if self.agent_engine is None:
            return
        text = (message.text or message.caption or "").strip()
        temp_photo_path: str | None = None
        try:
            media_msg: BotMessage | None = None
            ext = ".jpg"
            if getattr(message, "photo", None):
                media_msg = message
                ext = ".jpg"
            elif getattr(message, "document", None):
                media_msg = message
                doc_name = getattr(message.document, "file_name", None) or ""
                suffix = Path(doc_name).suffix.lower() if doc_name else ""
                ext = suffix if suffix and len(suffix) <= 8 else ".bin"
            elif getattr(message, "reply_to_message", None):
                rep = message.reply_to_message
                if getattr(rep, "photo", None):
                    media_msg = rep
                    ext = ".jpg"
                elif getattr(rep, "document", None):
                    media_msg = rep
                    doc_name = getattr(rep.document, "file_name", None) or ""
                    suffix = Path(doc_name).suffix.lower() if doc_name else ""
                    ext = suffix if suffix and len(suffix) <= 8 else ".bin"

            if media_msg is not None:
                media_dir = Path(tempfile.gettempdir()) / "nexapilot_media"
                media_dir.mkdir(parents=True, exist_ok=True)
                dl_path = str(media_dir / f"np_agent_{owner_id}_{media_msg.id}_{uuid.uuid4().hex[:6]}{ext}")
                downloaded = await self.client.download_media(media_msg, file_name=dl_path)
                if downloaded and os.path.isfile(str(downloaded)):
                    temp_photo_path = str(downloaded)
                if not text:
                    text = "I attached a photo/file. Inspect it, set it as my profile photo if appropriate, or ask me what to do."

            res = await self.agent_engine.run_agent_chat(
                owner_id,
                text,
                trigger_source="bot_chat",
                chat_key="bot",
                attached_photo_path=temp_photo_path,
            )
        finally:
            if temp_photo_path and os.path.isfile(temp_photo_path):
                try:
                    os.remove(temp_photo_path)
                except Exception:
                    pass

        # Keep agent chat FSM alive until user taps Exit
        await self.cache.set_fsm(owner_id, {"flow": "agent_chat"}, ttl=1800)
        reply_clean = self._clean_agent_markdown(res.get("reply") or "Done.")
        r = RichText()
        r.line("AI Agent Reply", icon="ai_agent")
        r.line(reply_clean or "Done.")
        events = res.get("tool_events") or []
        if events:
            r.line("")
            for ev in events[:8]:
                r.line(
                    f"Tool {ev['tool']}: {'OK' if ev['ok'] else ev.get('status', 'DENIED')}",
                    icon="ai_task_done" if ev["ok"] else "lock",
                )
        kb = InlineKeyboardMarkup(
            [
                [
                    make_button("Permissions", "np:agent:perms", "ai_perms", style="primary"),
                    make_button("Exit Agent Chat", "np:agent:exit", "ai_exit", style="danger"),
                ]
            ]
        )
        await self.send_ui(chat_id, r, kb)

    async def _view_agent_logs(self, cq: CallbackQuery, owner_id: int) -> None:
        logs = await self.db.list_agent_action_logs(owner_id, limit=5)
        r = RichText()
        r.line("Recent AI Agent Action Logs (Last 5)", icon="ai_log")
        r.line("==================================")
        if not logs:
            r.line("No tool actions recorded yet.")
        else:
            for item in logs:
                st = str(item.get("status") or "").upper()
                ic = "ai_task_done" if st == "SUCCESS" else ("lock" if st == "DENIED" else "warn")
                r.line(f"[{st}] {item.get('tool_name')} ({item.get('trigger_source')})", icon=ic)
                if item.get("result_summary"):
                    r.line(f"  {str(item['result_summary'])[:110]}")
        kb = InlineKeyboardMarkup(
            [
                [make_button("Refresh Logs", "np:agent:logs", "refresh", style="primary")],
                [
                    make_button("Back to AI Agent", "np:agent", "back", style="primary"),
                    make_button("Main Menu", "np:home", "home", style="primary"),
                ],
            ]
        )
        await self.edit_ui(cq, r, kb)

    async def _view_agent_jobs(self, cq: CallbackQuery, owner_id: int) -> None:
        sched = getattr(self.agent_engine, "agent_scheduler", None) if self.agent_engine else None
        if sched is None:
            r = RichText()
            r.line("Universal Agent Scheduler is currently unavailable.", icon="warn")
            await self.edit_ui(
                cq,
                r,
                InlineKeyboardMarkup([[make_button("Back to AI Agent", "np:agent", "back", style="primary")]]),
            )
            return

        jobs = await sched.list_user_jobs(owner_id, status="all")
        r = RichText()
        r.line(f"AI Agent Scheduled Jobs ({len(jobs)})", icon="ai_agent")
        r.line("==================================")
        rows: list[list[InlineKeyboardButton]] = []

        if not jobs:
            r.line("No scheduled routines yet.")
            r.line("Ask your AI Agent to repeat any forward, group post, or daily task!", icon="spark")
        else:
            for job in jobs[:8]:
                jid = str(job.get("id") or "")
                st = str(job.get("status") or "paused").lower()
                mode_tag = "Direct Tool" if job.get("execution_mode") == "direct_tool" else "AI Routine"
                sched_lbl = str(job.get("schedule_label") or job.get("schedule_type") or "")
                runs = int(job.get("run_count") or 0)
                max_r = job.get("max_runs")
                run_str = f"{runs}/{max_r}" if max_r else str(runs)
                st_icon = "ok" if st == "active" else ("cmp_paused" if st == "paused" else "ai_task_done")
                r.line(f"[{st.upper()}] {jid} — {str(job.get('title') or '')[:42]}", icon=st_icon)
                r.line(f"  {mode_tag} | {sched_lbl} | Runs: {run_str}")
                if job.get("last_error"):
                    r.line(f"  Last note: {str(job['last_error'])[:80]}")

                btn_row: list[InlineKeyboardButton] = []
                if st == "active":
                    btn_row.append(
                        make_button(f"Pause {jid}", f"np:agent:job:pause:{jid}", "pause", style="primary")
                    )
                elif st in ("paused", "stopped"):
                    btn_row.append(
                        make_button(f"Resume {jid}", f"np:agent:job:resume:{jid}", "ai_perm_on", style="success")
                    )
                btn_row.append(
                    make_button(f"Delete {jid}", f"np:agent:job:delete:{jid}", "delete", style="danger")
                )
                rows.append(btn_row)

        rows.append([make_button("Refresh Jobs", "np:agent:jobs", "refresh", style="primary")])
        rows.append(
            [
                make_button("Back to AI Agent", "np:agent", "back", style="primary"),
                make_button("Main Menu", "np:home", "home", style="primary"),
            ]
        )
        await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))

    async def _handle_agent_job_action(
        self, cq: CallbackQuery, owner_id: int, job_id: str, action: str
    ) -> None:
        sched = getattr(self.agent_engine, "agent_scheduler", None) if self.agent_engine else None
        if sched is None:
            return
        res = await sched.manage_job(owner_id, job_id, action)
        try:
            await cq.answer(str(res.get("message") or "Updated.")[:180], show_alert=not bool(res.get("ok")))
        except Exception:
            pass
        await self._view_agent_jobs(cq, owner_id)

    async def _show_upgrade_wall(
        self,
        cq: CallbackQuery,
        owner_id: int,
        feature_name: str,
        required_plan: str = "premium",
    ) -> None:
        """Render a clean upgrade prompt when a user taps a plan-locked feature."""
        req = str(required_plan or "premium").strip().lower()
        plan_label = "Ultra Premium" if req == "ultra" else "Premium or Ultra Premium"
        plan_icon = "ultra" if req == "ultra" else "premium"

        r = RichText()
        r.line(f"{feature_name} — Locked", icon="lock")
        r.line("==================================")
        r.line(
            f"This feature requires an active {plan_label} plan.",
            icon=plan_icon,
        )
        r.line("Upgrade now for instant access, or invite friends to earn free days!", icon="gift")

        kb = InlineKeyboardMarkup(
            [
                [make_button("Upgrade / View Plans", "np:plans", "upgrade", style="success")],
                [make_button("Refer & Earn Free Days", "np:ref", "referral", style="primary")],
                [make_button("Back to Home", "np:home", "home", style="primary")],
            ]
        )
        await self.edit_ui(cq, r, kb)

    # =========================================================================
    # Phase 1: Escrow Interactive Callbacks, Notifications & Group Guard
    # =========================================================================

    async def telegram_unmute_user(self, group_chat_id: int, user_id: int) -> None:
        """Restore send-message permissions when a timed mute expires."""
        try:
            from ftmgram.types import ChatPermissions

            await self.client.restrict_chat_member(
                chat_id=int(group_chat_id),
                user_id=int(user_id),
                permissions=ChatPermissions(can_send_messages=True),
            )
        except Exception as exc:
            logger.debug("Auto-unmute restrict_chat_member skipped (%s/%s): %s", group_chat_id, user_id, exc)

    async def _resolve_group_username(self, group_chat_id: int, username: str) -> Any:
        """Resolve @username strictly as a verified member of group_chat_id (cache -> Telegram get_chat_member)."""
        from escrow_ai_coordinator import ResolvedMember

        clean = str(username or "").strip().lstrip("@").lower()
        if not clean:
            return None
        cached = self._group_member_cache.get((int(group_chat_id), clean))
        if cached:
            return ResolvedMember(
                user_id=int(cached["user_id"]),
                username=cached.get("username") or clean,
                display_name=cached.get("display_name"),
                is_member=True,
            )
        try:
            member = await self.client.get_chat_member(int(group_chat_id), f"@{clean}")
            u = getattr(member, "user", None)
            st = str(getattr(member, "status", "") or "").lower()
            if u and not getattr(u, "is_bot", False) and not any(k in st for k in ("left", "kicked", "banned")):
                dname = " ".join(filter(None, [getattr(u, "first_name", ""), getattr(u, "last_name", "")])).strip()
                self._group_member_cache[(int(group_chat_id), clean)] = {
                    "user_id": int(u.id),
                    "username": getattr(u, "username", None) or clean,
                    "display_name": dname,
                }
                return ResolvedMember(
                    user_id=int(u.id),
                    username=getattr(u, "username", None) or clean,
                    display_name=dname,
                    is_member=True,
                )
        except Exception:
            pass
        return None

    async def post_escrow_group_event(
        self,
        deal: dict[str, Any],
        title: str,
        lines: list[str],
        *,
        icon: str = "payment",
        reply_markup: Any = None,
    ) -> bool:
        """
        Owner Rule (2026-12-15): Post ALL escrow deal/money cards strictly into the deal's group_chat_id.
        NEVER sends deal/money notifications to a private user DM (chat_id >= 0).
        """
        raw_gid = deal.get("group_chat_id")
        if raw_gid is None or int(raw_gid) >= 0:
            logger.warning("Refused to post escrow event outside a group (group_chat_id=%s)", raw_gid)
            return False
        r = RichText()
        r.line(title, icon=icon)
        for ln in lines:
            if ln:
                r.line(str(ln))
        try:
            await self.send_ui(int(raw_gid), r, reply_markup)
            return True
        except Exception as exc:
            logger.warning("Failed to post escrow group event to %s: %s", raw_gid, exc)
            return False

    async def notify_escrow_offer_update(self, result: dict[str, Any]) -> None:
        """Post reassigned admin offer or expiry notice directly in the deal's Telegram group (NEVER DM)."""
        from escrow_service import format_user_mention

        deal = result.get("deal") or {}
        did = deal.get("id", "")
        buyer_tag = format_user_mention(deal.get("buyer_id"), deal.get("buyer_username"))
        if result.get("action") == "reassigned" and result.get("reassigned_admin"):
            new_adm = result["reassigned_admin"]
            adm_tag = format_user_mention(
                new_adm.get("telegram_user_id"),
                new_adm.get("username"),
                new_adm.get("display_name"),
            )
            kb = InlineKeyboardMarkup(
                [
                    [
                        make_button("Accept Deal", f"np:esc:offer:accept:{did}", "approve", style="success"),
                        make_button("Decline", f"np:esc:offer:decline:{did}", "reject", style="danger"),
                    ]
                ]
            )
            await self.post_escrow_group_event(
                deal,
                f"Escrow Deal Offer Reassigned — {did}",
                [
                    f"নতুন নির্ধারিত এডমিন: {adm_tag} | ক্রেতা: {buyer_tag}",
                    f"আইটেম: {deal.get('item_description', '')}",
                    f"টাকা: ৳{deal.get('amount')} | ফি: ৳{deal.get('fee_amount')} | মোট দেয়: ৳{deal.get('buyer_total_payable') or deal.get('amount')}",
                    "৫ মিনিটের মধ্যে এই গ্রুপেই Accept অথবা Decline চাপুন।",
                ],
                icon="payment",
                reply_markup=kb,
            )
        elif result.get("action") == "expired":
            await self.post_escrow_group_event(
                deal,
                f"Deal {did} Expired",
                [
                    f"ক্রেতা: {buyer_tag}",
                    "সময়মতো কোনো অনলাইন এডমিন Accept করেননি। অনুগ্রহ করে গ্রুপে পুনরায় `/deal` দিন।",
                ],
                icon="warn",
            )

    async def _handle_escrow_callback(self, cq: CallbackQuery, actor_id: int, data: str) -> None:
        if self.escrow_service is None:
            return
        from escrow_service import EscrowPermissionError, EscrowValidationError, format_user_mention

        parts = data.split(":")
        # Patterns:
        # np:esc:prop:confirm:{prop_id} | np:esc:prop:cancel:{prop_id}
        # np:esc:offer:accept:{deal_id} | np:esc:offer:decline:{deal_id}
        # np:esc:pay:approve:{deal_id}  | np:esc:pay:reject:{deal_id}
        # np:esc:deliver:{deal_id}
        # np:esc:confirm:{deal_id}      | np:esc:dispute:{deal_id}
        # np:esc:wallet:approve:{admin_id} | np:esc:wallet:reject:{admin_id}
        try:
            from escrow_ai_coordinator import is_anonymous_admin_actor

            cq_msg = getattr(cq, "message", None)
            cq_chat_id = int(cq_msg.chat.id) if (cq_msg and getattr(cq_msg, "chat", None)) else None
            cq_user = getattr(cq, "from_user", None)
            if is_anonymous_admin_actor(
                user_id=actor_id,
                username=getattr(cq_user, "username", None) if cq_user else None,
                chat_id=cq_chat_id,
            ):
                if self._escrow_ai_coordinator is not None and cq_chat_id is not None:
                    await self._escrow_ai_coordinator.check_and_warn_anonymous_admin(
                        chat_id=cq_chat_id,
                        user_id=actor_id,
                        username=getattr(cq_user, "username", None) if cq_user else None,
                        attempted_action=f"callback:{data}",
                    )
                try:
                    await cq.answer(
                        "🚫 Anonymous Admin হিসেবে Escrow অ্যাকশন করা যাবে না। 'Remain Anonymous' বন্ধ করুন।",
                        show_alert=True,
                    )
                except Exception:
                    pass
                return

            if len(parts) >= 5 and parts[2] == "prop" and self._escrow_ai_coordinator is not None:
                action_kind = parts[3]
                prop_id = parts[4]
                if action_kind == "confirm":
                    res = await self._escrow_ai_coordinator.confirm_proposal(
                        proposal_id=prop_id, actor_id=actor_id
                    )
                    if res.get("scammer_alert"):
                        await self.edit_ui(
                            cq,
                            RichText().line(
                                f"🚨 স্ক্যামার অ্যালার্ট! ডিল {res['deal']['id']} বাতিল করা হয়েছে।", icon="warn"
                            ),
                        )
                        return
                    deal = res["deal"]
                    adm = res.get("assigned_admin") or {}
                    buyer_tag = format_user_mention(deal.get("buyer_id"), deal.get("buyer_username"))
                    seller_tag = format_user_mention(deal.get("seller_id"), deal.get("seller_username"))
                    adm_tag = format_user_mention(
                        deal.get("assigned_admin_id"), adm.get("username"), adm.get("display_name")
                    )
                    await self.edit_ui(cq, RichText().line(f"✅ ডিল {deal['id']} তৈরি হয়েছে!", icon="ok"))
                    kb = InlineKeyboardMarkup(
                        [
                            [
                                make_button("Accept Deal (Admin)", f"np:esc:offer:accept:{deal['id']}", "approve", style="success"),
                                make_button("Decline", f"np:esc:offer:decline:{deal['id']}", "reject", style="danger"),
                            ]
                        ]
                    )
                    await self.post_escrow_group_event(
                        deal,
                        f"নতুন Escrow ডিল — {deal['id']}",
                        [
                            f"ক্রেতা: {buyer_tag} | বিক্রেতা: {seller_tag}",
                            f"আইটেম: {deal['item_description']}",
                            f"দাম: ৳{deal['amount']} | ফি: ৳{deal['fee_amount']} ({deal.get('fee_payer', 'seller')})",
                            f"ক্রেতা পাঠাবেন: ৳{deal['buyer_total_payable']} | বিক্রেতা পাবেন: ৳{deal['seller_payout']}",
                            f"নির্ধারিত এডমিন: {adm_tag} — ৫ মিনিটের মধ্যে Accept চাপুন।",
                        ],
                        icon="payment",
                        reply_markup=kb,
                    )
                else:
                    await self._escrow_ai_coordinator.cancel_proposal(proposal_id=prop_id, actor_id=actor_id)
                    await self.edit_ui(cq, RichText().line("❌ ডিল প্রস্তাবটি বাতিল করা হয়েছে।", icon="warn"))
                return

            if len(parts) >= 5 and parts[2] == "offer":
                accept = parts[3] == "accept"
                deal_id = parts[4]
                res = await self.escrow_service.respond_to_deal_offer(
                    deal_id=deal_id, admin_id=actor_id, accept=accept
                )
                deal = res["deal"]
                buyer_tag = format_user_mention(deal.get("buyer_id"), deal.get("buyer_username"))
                seller_tag = format_user_mention(deal.get("seller_id"), deal.get("seller_username"))
                if accept:
                    pi = res["payment_instructions"]
                    adm_tag = format_user_mention(pi.get("admin_id"), pi.get("admin_username"), pi.get("admin_name"))
                    lines = [
                        f"এডমিন {adm_tag} ডিলটি Accept করেছেন।",
                        f"ক্রেতা: {buyer_tag} | বিক্রেতা: {seller_tag}",
                        f"মোট পাঠাতে হবে: ৳{pi['buyer_total_payable']} (ডিল: ৳{pi['amount']} + ফি: ৳{pi['fee_amount']} [{pi['fee_payer']}])",
                        f"এডমিনের নাম: {pi['admin_name']}",
                    ]
                    if pi.get("bkash_display"):
                        lines.append(f"bKash: {pi['bkash_display']}")
                    if pi.get("nagad_display"):
                        lines.append(f"Nagad: {pi['nagad_display']}")
                    lines.append(f"Reference (অবশ্যই লিখুন): {deal_id}")
                    lines.append(
                        f"টাকা পাঠিয়ে এই গ্রুপেই `/trx {deal_id} bkash <TrxID>` দিন (স্ক্রিনশট নয়, PIN/OTP কখনো দেবেন না)।"
                    )
                    await self.edit_ui(cq, RichText().line(f"Deal {deal_id} Accepted by {adm_tag}", icon="ok"))
                    await self.post_escrow_group_event(deal, f"Payment Instructions — Deal {deal_id}", lines, icon="payment")
                else:
                    await self.edit_ui(
                        cq, RichText().line(f"Deal {deal_id} Declined — reassigning in group...", icon="warn")
                    )
                    await self.notify_escrow_offer_update(res)
                return

            if len(parts) >= 5 and parts[2] == "pay":
                approve = parts[3] == "approve"
                deal_id = parts[4]
                res = await self.escrow_service.admin_review_payment(
                    deal_id=deal_id, admin_id=actor_id, approve=approve
                )
                deal = res["deal"]
                buyer_tag = format_user_mention(deal.get("buyer_id"), deal.get("buyer_username"))
                seller_tag = format_user_mention(deal.get("seller_id"), deal.get("seller_username"))
                if approve and res.get("ok"):
                    await self.edit_ui(cq, RichText().line(f"Payment Approved — {deal_id}", icon="ok"))
                    group_kb = InlineKeyboardMarkup(
                        [
                            [make_button("পণ্য দিয়েছি (Seller Only)", f"np:esc:deliver:{deal_id}", "approve", style="success")],
                            [
                                make_button("Confirm — পণ্য পেয়েছি (Buyer)", f"np:esc:confirm:{deal_id}", "approve", style="success"),
                                make_button("Dispute", f"np:esc:dispute:{deal_id}", "reject", style="danger"),
                            ],
                        ]
                    )
                    await self.post_escrow_group_event(
                        deal,
                        f"Payment Approved — Deal {deal_id}",
                        [
                            f"টাকা এডমিনের হাতে জমা হয়েছে (TrxID: {deal.get('payment_trx_id') or '-'})।",
                            f"বিক্রেতা {seller_tag}: ক্রেতাকে পণ্য দিন এবং নিচে 'পণ্য দিয়েছি' চাপুন।",
                            f"ক্রেতা {buyer_tag}: পণ্য বুঝে পাওয়ার পর 'Confirm' চাপুন, অথবা সমস্যা হলে 'Dispute' করুন।",
                        ],
                        icon="ok",
                        reply_markup=group_kb,
                    )
                elif approve and not res.get("ok"):
                    # Partial / overpayment mismatch warning posted in group
                    await self.post_escrow_group_event(
                        deal,
                        f"Payment Amount Mismatch — Deal {deal_id}",
                        [f"ক্রেতা {buyer_tag}: {res.get('warning', 'Amount mismatch detected.')}"],
                        icon="warn",
                    )
                    try:
                        await cq.answer(str(res.get("warning") or "Amount mismatch")[:190], show_alert=True)
                    except Exception:
                        pass
                else:
                    await self.edit_ui(cq, RichText().line(f"Payment Rejected — {deal_id}", icon="warn"))
                    await self.post_escrow_group_event(
                        deal,
                        f"Payment Rejected — Deal {deal_id}",
                        [
                            f"ক্রেতা {buyer_tag}: এডমিন আপনার TrxID রিজেক্ট করেছেন।",
                            f"সঠিক TrxID যাচাই করে এই গ্রুপেই `/trx {deal_id} bkash <TrxID>` দিন।",
                        ],
                        icon="warn",
                    )
                return

            if len(parts) >= 4 and parts[2] == "deliver":
                deal_id = parts[3]
                res = await self.escrow_service.seller_mark_delivered(deal_id=deal_id, seller_id=actor_id)
                deal = res["deal"]
                buyer_tag = format_user_mention(deal.get("buyer_id"), deal.get("buyer_username"))
                seller_tag = format_user_mention(deal.get("seller_id"), deal.get("seller_username"))
                await self.edit_ui(cq, RichText().line(f"Deal {deal_id} marked as Delivered.", icon="ok"))
                buy_kb = InlineKeyboardMarkup(
                    [
                        [
                            make_button("Confirm — পণ্য পেয়েছি (Buyer)", f"np:esc:confirm:{deal_id}", "approve", style="success"),
                            make_button("Dispute", f"np:esc:dispute:{deal_id}", "reject", style="danger"),
                        ]
                    ]
                )
                await self.post_escrow_group_event(
                    deal,
                    f"Item Delivered — Deal {deal_id}",
                    [
                        f"বিক্রেতা {seller_tag} পণ্য ডেলিভারি মার্ক করেছেন।",
                        f"ক্রেতা {buyer_tag}: পণ্য বুঝে পেলে Confirm চাপুন, সমস্যা হলে Dispute করুন।",
                    ],
                    icon="ok",
                    reply_markup=buy_kb,
                )
                return

            if len(parts) >= 4 and parts[2] == "confirm":
                deal_id = parts[3]
                res = await self.escrow_service.buyer_confirm_delivery(deal_id=deal_id, buyer_id=actor_id)
                deal = res["deal"]
                adm = await self.escrow_service.store.get_escrow_admin(int(deal["assigned_admin_id"])) if deal.get("assigned_admin_id") else None
                adm_tag = format_user_mention(
                    deal.get("assigned_admin_id"),
                    adm.get("username") if adm else None,
                    adm.get("display_name") if adm else None,
                )
                seller_tag = format_user_mention(deal.get("seller_id"), deal.get("seller_username"))
                await self.edit_ui(cq, RichText().line(f"Deal {deal_id} Confirmed by Buyer!", icon="ok"))
                await self.post_escrow_group_event(
                    deal,
                    f"Delivery Confirmed — Release Funds ({deal_id})",
                    [
                        f"ক্রেতা পণ্য বুঝে পাওয়া কনফার্ম করেছেন!",
                        f"এডমিন {adm_tag}: বিক্রেতা {seller_tag}-কে ৳{res['seller_payout']} পাঠিয়ে Release TrxID সাবমিট করুন।",
                    ],
                    icon="payment",
                )
                return

            if len(parts) >= 4 and parts[2] == "dispute":
                deal_id = parts[3]
                res = await self.escrow_service.open_dispute(
                    deal_id=deal_id, actor_id=actor_id, reason="Dispute button clicked by participant"
                )
                deal = res["deal"]
                adm = await self.escrow_service.store.get_escrow_admin(int(deal["assigned_admin_id"])) if deal.get("assigned_admin_id") else None
                adm_tag = format_user_mention(
                    deal.get("assigned_admin_id"),
                    adm.get("username") if adm else None,
                    adm.get("display_name") if adm else None,
                )
                await self.edit_ui(cq, RichText().line(f"Dispute Opened — Deal {deal_id}", icon="warn"))
                await self.post_escrow_group_event(
                    deal,
                    f"DISPUTE OPENED — Deal {deal_id}",
                    [
                        f"Dispute খুলেছেন: User {actor_id} | হোল্ডিং এডমিন: {adm_tag}",
                        "নিয়ম: টাকা ধরে রাখা এডমিন একা সিদ্ধান্ত নিতে পারবেন না। Owner অথবা অন্য ২ জন এডমিন `/vote` দিয়ে সিদ্ধান্ত দেবেন।",
                    ],
                    icon="warn",
                )
                return

            if len(parts) >= 5 and parts[2] == "wallet":
                approve = parts[3] == "approve"
                target_admin_id = int(parts[4])
                await self.escrow_service.review_wallet_change(
                    owner_id=actor_id, admin_id=target_admin_id, approve=approve
                )
                await self.edit_ui(
                    cq,
                    RichText().line(
                        f"Wallet change for admin {target_admin_id} {'APPROVED' if approve else 'REJECTED'}.",
                        icon="ok" if approve else "warn",
                    ),
                )
                return
        except (EscrowPermissionError, EscrowValidationError) as exc:
            # Polite refusal via callback alert — NEVER overwrite the group deal card or mutate state!
            try:
                await cq.answer(f"🚫 {exc}"[:195], show_alert=True)
            except Exception:
                pass

    async def _handle_group_moderation_message(self, message: BotMessage) -> None:
        """
        Phase 1 + Phase 2 Group Engine:
        - Slash commands (/deal, /warn, /mute, /ban, /scammer + Rose commands) with strict permission checks
        - New-member welcome + captcha challenge
        - Fake-admin impersonation + Link/Forward locks + Flood/Spam auto-warn
        - #note lookup, @admin report, keyword filters, and Context-Aware Detection (Bangla/Banglish)
        """
        if self.moderation_service is None or self.escrow_service is None:
            return
        chat = getattr(message, "chat", None)
        if not chat:
            return
        gid = int(chat.id)

        # 0. New chat members: Welcome + optional Captcha challenge
        new_members = getattr(message, "new_chat_members", None) or []
        if new_members:
            try:
                settings = await self.moderation_service.get_group_settings(gid)
                for member in new_members:
                    if getattr(member, "is_bot", False):
                        continue
                    m_name = getattr(member, "first_name", "") or "Member"
                    w_txt = await self.moderation_service.format_welcome(
                        group_chat_id=gid, member_name=m_name, group_title=getattr(chat, "title", "") or ""
                    )
                    if w_txt:
                        await self.send_ui(gid, RichText().line(w_txt, icon="sparkles"))
                    if settings.get("captcha_enabled"):
                        ch = await self.moderation_service.create_captcha_challenge(
                            group_chat_id=gid, user_id=int(member.id)
                        )
                        await self.send_ui(
                            gid,
                            RichText()
                            .line(f"👋 স্বাগতম {m_name}! ভেরিফাই করতে উত্তর দিন: `/verify <উত্তর>`", icon="shield")
                            .line(f"প্রশ্ন: {ch['question']}"),
                        )
            except Exception as exc:
                logger.debug("New member welcome/captcha skipped: %s", exc)
            return

        sender = getattr(message, "from_user", None)
        sender_chat = getattr(message, "sender_chat", None)
        sender_chat_id = int(sender_chat.id) if sender_chat is not None else None
        if sender is not None and getattr(sender, "is_bot", False) and int(sender.id) != 1087968824:
            return
        if sender is None and sender_chat_id != gid:
            return
        uid: int | None = int(sender.id) if sender is not None else None
        uname = getattr(sender, "username", None) if sender is not None else None
        display_name_full = (
            " ".join(filter(None, [getattr(sender, "first_name", ""), getattr(sender, "last_name", "")])).strip()
            if sender is not None
            else ""
        )
        txt = (getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()

        # Cache verified group member username for instant @username resolution
        if uid is not None and uname and uid != 1087968824:
            self._group_member_cache[(gid, str(uname).lstrip("@").lower())] = {
                "user_id": uid,
                "username": str(uname).lstrip("@"),
                "display_name": display_name_full,
            }

        # Lazily sync Telegram owner/admins once per TTL so existing groups (@tedtbuysell) are auto-discovered in Panel
        if self._group_agent is not None:
            try:
                await self._group_agent.sync_group_admins(
                    gid,
                    force=False,
                    group_title=str(getattr(chat, "title", "") or ""),
                    group_username=getattr(chat, "username", None),
                )
            except Exception:
                pass

        # 1. Backup Slash Commands (/deal, /trx, /warn, /mute, /ban, /scammer, Rose commands)
        if txt.startswith("/") and self._escrow_cmd_router is not None:
            reply_msg = getattr(message, "reply_to_message", None)
            reply_user = getattr(reply_msg, "from_user", None) if reply_msg else None
            res = await self._escrow_cmd_router.execute(
                chat_id=gid,
                actor_id=uid,
                actor_username=uname,
                sender_chat_id=sender_chat_id,
                text=txt,
                reply_to_user_id=int(reply_user.id) if reply_user else None,
                reply_to_username=getattr(reply_user, "username", None) if reply_user else None,
                reply_to_message_id=int(reply_msg.id) if reply_msg else None,
            )
            if res.get("handled"):
                tg_act = res.get("telegram_action")
                try:
                    if tg_act == "ban" and res.get("target_user_id"):
                        for target_gid in res.get("synced_group_ids") or [gid]:
                            try:
                                await self.client.ban_chat_member(int(target_gid), int(res["target_user_id"]))
                            except Exception:
                                pass
                    elif tg_act == "pin" and res.get("message_id"):
                        await self.client.pin_chat_message(gid, int(res["message_id"]))
                    elif tg_act == "purge":
                        cnt = int(res.get("count") or 10)
                        msg_ids = [int(message.id) - i for i in range(cnt + 1) if int(message.id) - i > 0]
                        if msg_ids:
                            await self.client.delete_messages(gid, msg_ids)
                except Exception as exc:
                    logger.debug("Telegram action %s failed: %s", tg_act, exc)
                if res.get("reply"):
                    kb = None
                    if res.get("group_offer_deal_id"):
                        did = str(res["group_offer_deal_id"])
                        kb = InlineKeyboardMarkup(
                            [
                                [
                                    make_button("Accept Deal (Admin)", f"np:esc:offer:accept:{did}", "approve", style="success"),
                                    make_button("Decline", f"np:esc:offer:decline:{did}", "reject", style="danger"),
                                ]
                            ]
                        )
                    elif res.get("group_pay_deal_id"):
                        did = str(res["group_pay_deal_id"])
                        kb = InlineKeyboardMarkup(
                            [
                                [
                                    make_button("Approve Payment (Admin)", f"np:esc:pay:approve:{did}", "approve", style="success"),
                                    make_button("Reject TrxID", f"np:esc:pay:reject:{did}", "reject", style="danger"),
                                ]
                            ]
                        )
                    try:
                        await self.send_ui(gid, RichText().line(str(res["reply"])), kb)
                    except Exception:
                        pass
                return

        try:
            from escrow_ai_coordinator import GroupMessageContext, is_anonymous_admin_actor
            from group_agent_brain import GroupAgentMessage

            if is_anonymous_admin_actor(
                user_id=uid, sender_chat_id=sender_chat_id, chat_id=gid, username=uname
            ):
                if self._escrow_ai_coordinator is not None and txt:
                    ai_anon = await self._escrow_ai_coordinator.handle_group_message(
                        GroupMessageContext(
                            group_chat_id=gid,
                            sender_id=uid,
                            sender_username=uname,
                            sender_chat_id=sender_chat_id,
                            text=txt,
                        )
                    )
                    if ai_anon.get("handled") and ai_anon.get("reply_text"):
                        await self.send_ui(gid, RichText().line(str(ai_anon["reply_text"])))
                        return
                # Anonymous admin may still ask general questions, while any rule-change/deal/mod action stays blocked
                if self._group_agent is not None and txt:
                    reply_msg = getattr(message, "reply_to_message", None)
                    reply_user = getattr(reply_msg, "from_user", None) if reply_msg else None
                    ga_anon = await self._group_agent.handle_message(
                        GroupAgentMessage(
                            group_chat_id=gid,
                            group_title=str(getattr(chat, "title", "") or ""),
                            group_username=getattr(chat, "username", None),
                            sender_id=uid,
                            sender_username=uname,
                            sender_display_name=display_name_full,
                            sender_chat_id=sender_chat_id,
                            is_telegram_group_admin=False,
                            text=txt,
                            reply_to_is_bot=bool(reply_user and getattr(reply_user, "is_bot", False)),
                            recent_messages=list(self._group_recent_msgs.get(gid) or []),
                        )
                    )
                    if ga_anon.get("handled") and ga_anon.get("reply_text"):
                        await self.send_ui(gid, RichText().line(str(ga_anon["reply_text"])))
                return

            assert uid is not None
            is_owner = self.moderation_service.is_owner(uid)
            is_adm_or_owner = await self.moderation_service.is_admin_or_owner(uid)

            # 2. Fake Admin Impersonation Check (non-owners)
            if not is_owner:
                admins = await self.escrow_service.store.list_escrow_admins(only_active=True)
                display_name = " ".join(
                    filter(None, [getattr(sender, "first_name", ""), getattr(sender, "last_name", "")])
                ).strip()
                imp = self.moderation_service.check_fake_admin_impersonation(
                    user_id=uid,
                    display_name=display_name,
                    username=uname,
                    registered_admins=admins,
                )
                if imp.get("is_impersonator"):
                    alert = RichText()
                    alert.line("FAKE ADMIN ALERT!", icon="warn")
                    alert.line(f"User {display_name} (@{uname or 'none'} | ID: {uid})")
                    alert.line(str(imp.get("reason") or "Impersonating a registered escrow admin."))
                    try:
                        await self.send_ui(gid, alert)
                    except Exception:
                        pass

                # 3. Link Lock & Forward Lock (Rose replacement)
                is_fwd = bool(
                    getattr(message, "forward_date", None)
                    or getattr(message, "forward_from", None)
                    or getattr(message, "forward_from_chat", None)
                )
                lock_res = await self.moderation_service.check_locks(
                    group_chat_id=gid, user_id=uid, text=txt, is_forwarded=is_fwd
                )
                if lock_res.get("violated"):
                    try:
                        await self.client.delete_messages(gid, int(message.id))
                    except Exception:
                        pass
                    w_res = await self.moderation_service.issue_warning(
                        group_chat_id=gid,
                        target_user_id=uid,
                        target_username=uname,
                        reason=str(lock_res.get("reason") or lock_res.get("lock_type")),
                        issued_by=0,
                        is_system=True,
                    )
                    try:
                        await self.send_ui(
                            gid,
                            RichText().line(
                                f"🔒 {lock_res.get('reason')} (Warning #{w_res['warning_number']})", icon="warn"
                            ),
                        )
                    except Exception:
                        pass
                    return

                # 4. Flood / Spam Auto-Delete + Warning
                spam = self.moderation_service.check_flood_spam(
                    group_chat_id=gid, user_id=uid, message_text=txt
                )
                if spam.get("is_spam"):
                    try:
                        await self.client.delete_messages(gid, int(message.id))
                    except Exception:
                        pass
                    w_res = await self.moderation_service.issue_warning(
                        group_chat_id=gid,
                        target_user_id=uid,
                        target_username=uname,
                        reason=str(spam.get("reason") or "Flood/Spam"),
                        issued_by=0,
                        is_system=True,
                    )
                    r_warn = RichText()
                    r_warn.line(f"Auto-Warning #{w_res['warning_number']} ({w_res['punishment']})", icon="warn")
                    r_warn.line(f"User {uid}: {spam.get('reason')}")
                    try:
                        await self.send_ui(gid, r_warn)
                    except Exception:
                        pass
                    return

            # 5. #note lookup & @admin report
            if txt.startswith("#") and len(txt.split()) == 1:
                note = await self.moderation_service.get_note(group_chat_id=gid, note_name=txt)
                if note:
                    await self.send_ui(gid, RichText().line(str(note["content"])))
                    return

            if "@admin" in txt.lower():
                reply_msg = getattr(message, "reply_to_message", None)
                reply_user = getattr(reply_msg, "from_user", None) if reply_msg else None
                rep = await self.moderation_service.report_to_admins(
                    group_chat_id=gid,
                    reporter_id=uid,
                    reported_user_id=int(reply_user.id) if reply_user else None,
                    reason=txt[:250],
                    message_id=int(reply_msg.id) if reply_msg else int(message.id),
                )
                await self.send_ui(gid, RichText().line("📣 রিপোর্টটি এডমিনদের কাছে পাঠানো হয়েছে।", icon="ok"))
                for aid in rep.get("notify_admin_ids") or []:
                    try:
                        await self.send_ui(
                            int(aid),
                            RichText().line(f"🚨 Group {gid} @admin report from {uid}: {txt[:200]}", icon="warn"),
                        )
                    except Exception:
                        pass
                return

            # 6. Context-Aware Text Detection (ck/check, inbox/DM warning, skip)
            recent = self._group_recent_msgs.setdefault(gid, [])
            recent_texts = [str(m.get("text") or "") for m in recent]
            settings = await self.moderation_service.get_group_settings(gid)
            if self._context_detector is not None and txt and settings.get("context_ai_enabled", True):
                user_deals = await self.escrow_service.store.list_deals(user_id=uid, limit=10)
                sender_role = "owner" if is_owner else ("admin" if is_adm_or_owner else "member")
                decision = await self._context_detector.analyze(
                    group_chat_id=gid,
                    sender_id=uid,
                    sender_role=sender_role,
                    text=txt,
                    active_deals=user_deals,
                    recent_messages=recent_texts,
                )
                if decision.should_reply and decision.reply_text:
                    # Group-only rule: all deal/payment prompts & admin tags stay inside the group (never DM)
                    await self.send_ui(gid, RichText().line(decision.reply_text))
                    recent.append({"user_id": uid, "username": uname, "display_name": display_name_full, "text": txt[:240]})
                    if len(recent) > 12:
                        del recent[:-12]
                    return

            # 7. AI-First Conversational Escrow (natural Bangla/Banglish/English deal intent -> confirm card)
            if self._escrow_ai_coordinator is not None and txt and settings.get("context_ai_enabled", True):
                reply_msg = getattr(message, "reply_to_message", None)
                reply_user = getattr(reply_msg, "from_user", None) if reply_msg else None
                reply_dname = (
                    " ".join(filter(None, [getattr(reply_user, "first_name", ""), getattr(reply_user, "last_name", "")])).strip()
                    if reply_user is not None
                    else ""
                )
                ai_res = await self._escrow_ai_coordinator.handle_group_message(
                    GroupMessageContext(
                        group_chat_id=gid,
                        sender_id=uid,
                        sender_username=uname,
                        sender_display_name=display_name_full,
                        sender_chat_id=sender_chat_id,
                        text=txt,
                        reply_to_user_id=int(reply_user.id) if reply_user else None,
                        reply_to_username=getattr(reply_user, "username", None) if reply_user else None,
                        reply_to_display_name=reply_dname,
                        reply_to_text=(
                            getattr(reply_msg, "text", None) or getattr(reply_msg, "caption", None) or ""
                        ).strip()
                        if reply_msg
                        else "",
                        reply_to_is_bot=bool(reply_user and getattr(reply_user, "is_bot", False)),
                        recent_messages=list(recent),
                    )
                )
                if ai_res.get("handled") and ai_res.get("reply_text"):
                    kb = None
                    btns = ai_res.get("buttons") or []
                    if btns:
                        kb = InlineKeyboardMarkup(
                            [
                                [
                                    make_button(
                                        b["text"],
                                        b["callback_data"],
                                        "approve" if b.get("style") == "success" else "reject",
                                        style=b.get("style", "primary"),
                                    )
                                    for b in btns
                                ]
                            ]
                        )
                    await self.send_ui(gid, RichText().line(str(ai_res["reply_text"])), kb)
                    recent.append({"user_id": uid, "username": uname, "display_name": display_name_full, "text": txt[:240]})
                    if len(recent) > 12:
                        del recent[:-12]
                    return

            # 8. Per-Group Smart Agent Brain (admin sync, owner-master management, natural moderation, watchlist, rules, Q&A)
            if self._group_agent is not None and txt and settings.get("context_ai_enabled", True):
                reply_msg = getattr(message, "reply_to_message", None)
                reply_user = getattr(reply_msg, "from_user", None) if reply_msg else None
                reply_dname = (
                    " ".join(filter(None, [getattr(reply_user, "first_name", ""), getattr(reply_user, "last_name", "")])).strip()
                    if reply_user is not None
                    else ""
                )
                ga_msg = GroupAgentMessage(
                    group_chat_id=gid,
                    group_title=str(getattr(chat, "title", "") or ""),
                    group_username=getattr(chat, "username", None),
                    sender_id=uid,
                    sender_username=uname,
                    sender_display_name=display_name_full,
                    sender_chat_id=sender_chat_id,
                    is_telegram_group_admin=is_adm_or_owner,
                    text=txt,
                    reply_to_is_bot=bool(reply_user and getattr(reply_user, "is_bot", False)),
                    reply_to_user_id=int(reply_user.id) if reply_user else None,
                    reply_to_username=getattr(reply_user, "username", None) if reply_user else None,
                    reply_to_display_name=reply_dname or None,
                    reply_to_message_id=int(reply_msg.id) if reply_msg else None,
                    message_id=int(getattr(message, "id", 0) or 0) or None,
                    recent_messages=list(recent),
                )
                trig = self._group_agent.check_trigger(ga_msg)
                if trig.should_respond:
                    if not is_adm_or_owner and uid is not None:
                        try:
                            member_obj = await self.client.get_chat_member(gid, uid)
                            st_str = str(getattr(member_obj, "status", "")).lower()
                            if "owner" in st_str or "administrator" in st_str or "creator" in st_str:
                                ga_msg.is_telegram_group_admin = True
                        except Exception:
                            pass
                    ga_res = await self._group_agent.handle_message(ga_msg)
                    if ga_res.get("telegram_moderation_action"):
                        await self._execute_telegram_moderation_action(gid, ga_res["telegram_moderation_action"])
                    if ga_res.get("handled") and ga_res.get("reply_text"):
                        await self.send_ui(gid, RichText().line(str(ga_res["reply_text"])))
                        recent.append({"user_id": uid, "username": uname, "display_name": display_name_full, "text": txt[:240]})
                        if len(recent) > 20:
                            del recent[:-20]
                        return

            if txt:
                recent.append({"user_id": uid, "username": uname, "display_name": display_name_full, "text": txt[:240]})
                if len(recent) > 20:
                    del recent[:-20]

            # 9. Rose Keyword Filter auto-reply (fallback after context, AI-first escrow & group agent)
            if txt:
                flt = await self.moderation_service.match_keyword_filter(group_chat_id=gid, text=txt)
                if flt:
                    await self.send_ui(gid, RichText().line(str(flt["reply_text"])))
        except Exception as exc:
            logger.debug("Group moderation check skipped: %s", exc)

    async def _send_admin_dm(
        self,
        admin_user_id: int,
        text: str,
        buttons: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Send a private DM notification to an admin/owner. Returns False cleanly if DM is blocked or unstarted."""
        try:
            kb = None
            if buttons:
                kb = InlineKeyboardMarkup(
                    [
                        [
                            make_button(
                                str(b.get("text") or "Action"),
                                str(b.get("callback_data") or "np:noop"),
                                "approve" if b.get("style") == "success" else "reject",
                                style=str(b.get("style") or "primary"),
                            )
                            for b in buttons
                        ]
                    ]
                )
            await self.send_ui(int(admin_user_id), RichText().line(str(text)), kb)
            return True
        except Exception as exc:
            logger.warning("Admin DM to %s failed: %s", admin_user_id, exc)
            return False

    async def _fetch_telegram_group_admins(self, group_chat_id: int) -> list[dict[str, Any]]:
        """Automatically discover Telegram group creator/owner, admins, and bot permissions via Bot API."""
        gid = int(group_chat_id)
        results: list[dict[str, Any]] = []
        try:
            from pyrogram.enums import ChatMembersFilter

            async for m in self.client.get_chat_members(gid, filter=ChatMembersFilter.ADMINISTRATORS):
                u = getattr(m, "user", None)
                if u is None:
                    continue
                st_raw = str(getattr(m, "status", "")).lower()
                is_owner = "owner" in st_raw or "creator" in st_raw
                priv = getattr(m, "privileges", None)
                dname = " ".join(filter(None, [getattr(u, "first_name", ""), getattr(u, "last_name", "")])).strip()
                results.append(
                    {
                        "user_id": int(u.id),
                        "username": getattr(u, "username", None),
                        "display_name": dname,
                        "custom_title": getattr(m, "custom_title", None),
                        "status": "owner" if is_owner else "administrator",
                        "is_owner": is_owner,
                        "is_bot": bool(getattr(u, "is_bot", False)),
                        "is_self": bool(self.bot_user_id and int(u.id) == self.bot_user_id),
                        "is_anonymous": bool(getattr(priv, "is_anonymous", False)) if priv else False,
                        "can_restrict_members": bool(getattr(priv, "can_restrict_members", is_owner)) if priv else is_owner,
                        "can_delete_messages": bool(getattr(priv, "can_delete_messages", is_owner)) if priv else is_owner,
                        "can_promote_members": bool(getattr(priv, "can_promote_members", is_owner)) if priv else is_owner,
                        "can_pin_messages": bool(getattr(priv, "can_pin_messages", is_owner)) if priv else is_owner,
                    }
                )
        except Exception as exc:
            logger.warning("Failed to fetch Telegram admins for group %s: %s", gid, exc)
        return results

    async def _execute_telegram_moderation_action(self, gid: int, mod_act: dict[str, Any]) -> None:
        """Execute Telegram-level moderation action requested by PerGroupSmartAgent."""
        action = str(mod_act.get("action") or "").lower()
        target_uid = mod_act.get("target_user_id")
        try:
            if action == "ban" and target_uid:
                await self.client.ban_chat_member(gid, int(target_uid))
            elif action == "kick" and target_uid:
                await self.client.ban_chat_member(gid, int(target_uid))
                await self.client.unban_chat_member(gid, int(target_uid))
            elif action == "unban" and target_uid:
                await self.client.unban_chat_member(gid, int(target_uid))
            elif action == "mute" and target_uid:
                from datetime import datetime, timedelta, timezone
                from pyrogram.types import ChatPermissions

                dur = int(mod_act.get("duration_seconds") or 3600)
                until = datetime.now(timezone.utc) + timedelta(seconds=dur)
                await self.client.restrict_chat_member(
                    gid, int(target_uid), ChatPermissions(), until_date=until
                )
            elif action == "unmute" and target_uid:
                from pyrogram.types import ChatPermissions

                await self.client.restrict_chat_member(
                    gid,
                    int(target_uid),
                    ChatPermissions(can_send_messages=True, can_send_media_messages=True, can_send_other_messages=True),
                )
            elif action == "delete" and mod_act.get("reply_to_message_id"):
                await self.client.delete_messages(gid, int(mod_act["reply_to_message_id"]))
        except Exception as exc:
            logger.warning("Telegram moderation %s failed in group %s: %s", action, gid, exc)

    async def _handle_group_panel_callback(self, cq: CallbackQuery, user_id: int, data: str) -> None:
        """Button-by-button handler for Bengali-first Group Onboarding, Plans & Per-Group Control Panel."""
        svc = getattr(self, "_group_panel_service", None)
        if svc is None:
            r = RichText().line("⚠️ গ্রুপ কন্ট্রোল প্যানেল এখন লোড হচ্ছে, একটু পর আবার চেষ্টা করুন।")
            await self.edit_ui(cq, r, InlineKeyboardMarkup([[make_button("⬅️ হোম", "np:home", "home", style="primary")]]))
            return

        parts = data.split(":")
        action = parts[2] if len(parts) > 2 else "mygroups"

        # 1. "➕ আমাকে কেনাবেচা গ্রুপে যুক্ত করুন" -> Step 1: Choose Plan (with consistent group-count limits!)
        if action == "add":
            plans = await svc.list_plans()
            r = RichText()
            r.line("➕ আমাকে আপনার কেনাবেচা গ্রুপে যুক্ত করুন")
            r.line("প্রথমে আপনার গ্রুপের জন্য একটি প্ল্যান বেছে নিন (ফ্রি ট্রায়াল দিয়ে কোনো টাকা ছাড়াই শুরু করতে পারবেন):")
            r.line("")
            rows: list[list[InlineKeyboardButton]] = []
            for p in plans:
                price_txt = "ফ্রি" if float(p["price_bdt"]) <= 0 else f"{float(p['price_bdt']):.0f} টাকা/{p['duration_days']} দিন"
                r.line(
                    f"• {p['display_name_bn']} — {price_txt} | {p['max_groups']} গ্রুপ | {p['max_escrow_admins']} অ্যাডমিন | {p['monthly_deal_limit']} ডিল/মাস"
                )
                rows.append([make_button(f"বেছে নিন: {p['display_name_bn']} ({price_txt})", f"np:gp:addplan:{p['plan_code']}", "approve", style="success" if p["plan_code"] == "trial" else "primary")])
            rows.append([make_button("⬅️ হোম মেনু", "np:home", "home", style="primary")])
            await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))
            return

        # 2. Plan selected -> Show Telegram Add-to-Group URL button + Bengali permission guide
        if action == "addplan" and len(parts) > 3:
            plan_code = parts[3]
            info = svc.build_add_to_group_link(plan_code)
            r = RichText()
            r.line(f"🚀 গ্রুপে NexaPilot যুক্ত করুন ({plan_code.upper()})")
            r.line(info["guide_bn"])
            rows = [
                [InlineKeyboardButton("➕ টেলিগ্রাম গ্রুপে Admin হিসেবে যুক্ত করুন", url=info["add_group_url"])],
                [make_button("🏠 আমার গ্রুপসমূহ দেখুন", "np:gp:mygroups", "home", style="success")],
                [make_button("⬅️ প্ল্যান বদলান", "np:gp:add", "back", style="primary")],
            ]
            await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))
            return

        # 3. "💎 প্ল্যান ও ফি"
        if action == "plans":
            plans = await svc.list_plans()
            r = RichText()
            r.line("💎 গ্রুপ প্ল্যান ও ডিল ফি")
            r.line("প্রতিটি ডিলের Escrow ফি: ১,০০০ টাকা পর্যন্ত নির্দিষ্ট ২০ টাকা, আর ১,০০০ টাকার উপরে ২% (ক্রেতা/বিক্রেতা/ভাগাভাগি যেকোনোভাবে)।")
            r.line("")
            for p in plans:
                price_txt = "ফ্রি" if float(p["price_bdt"]) <= 0 else f"{float(p['price_bdt']):.0f} টাকা / {p['duration_days']} দিন"
                r.line(f"• {p['display_name_bn']}: {price_txt} ({p['max_groups']} গ্রুপ, {p['max_escrow_admins']} অ্যাডমিন, {p['monthly_deal_limit']} ডিল/মাস)")
            rows = [
                [make_button("➕ আমাকে কেনাবেচা গ্রুপে যুক্ত করুন", "np:gp:add", "add", style="success")],
                [make_button("🏠 আমার গ্রুপসমূহ", "np:gp:mygroups", "home", style="primary")],
                [make_button("⬅️ হোম মেনু", "np:home", "home", style="primary")],
            ]
            await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))
            return

        # 4. "❓ সাহায্য / কিভাবে কাজ করে"
        if action == "help":
            r = RichText()
            r.line("❓ NexaPilot কিভাবে কাজ করে?")
            r.line("১) গ্রুপ ওনার '➕ আমাকে কেনাবেচা গ্রুপে যুক্ত করুন' চেপে বটকে Admin হিসেবে গ্রুপে যোগ করবেন।")
            r.line("২) গ্রুপের সদস্যরা কোনো কমান্ড বা আইডি ছাড়াই স্বাভাবিক বাংলা/Banglish-এ ডিল করতে পারবেন।")
            r.line("৩) ডিলের সব কথা ও পেমেন্ট নির্দেশনা (মাস্কড ওয়ালেটসহ) গ্রুপেই থাকবে; ভেরিফাইড অ্যাডমিন টাকা ধরে রাখবেন।")
            r.line("৪) অ্যাডমিন ও ওনাররা প্রাইভেট Bot DM-এ নোটিফিকেশন ও কন্ট্রোল প্যানেল পাবেন।")
            rows = [
                [make_button("➕ আমাকে কেনাবেচা গ্রুপে যুক্ত করুন", "np:gp:add", "add", style="success")],
                [make_button("⬅️ হোম মেনু", "np:home", "home", style="primary")],
            ]
            await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))
            return

        # 5. Distinct flows for "🏠 আমার গ্রুপসমূহ", "📊 হিসাব-নিকাশ", and "🛡 Admin প্যানেল"
        if action in ("mygroups", "accounting", "adminpanel"):
            managed = await svc.list_user_managed_groups(user_id)
            if not managed:
                headings = {
                    "mygroups": "🏠 আমার পরিচালিত গ্রুপসমূহ",
                    "accounting": "📊 হিসাব-নিকাশ",
                    "adminpanel": "🛡 Admin প্যানেল",
                }
                empty_notes = {
                    "mygroups": "আপনার পরিচালিত কোনো গ্রুপ এখনো সিঙ্ক বা যুক্ত হয়নি। বট ইতিমধ্যে কোনো গ্রুপে অ্যাডমিন থাকলে ওই গ্রুপে যেকোনো একটি মেসেজ দিন অথবা নিচ থেকে নতুন গ্রুপ যুক্ত করুন।",
                    "accounting": "হিসাব-নিকাশ দেখার মতো কোনো পরিচালিত গ্রুপ এখনো পাওয়া যায়নি। আগে আপনার গ্রুপটি যুক্ত বা সিঙ্ক করুন।",
                    "adminpanel": "Admin প্যানেল দেখার মতো কোনো পরিচালিত গ্রুপ এখনো পাওয়া যায়নি। আগে আপনার গ্রুপটি যুক্ত বা সিঙ্ক করুন।",
                }
                r = RichText()
                r.line(headings[action])
                r.line(empty_notes[action])
                rows = [
                    [make_button("➕ আমাকে কেনাবেচা গ্রুপে যুক্ত করুন", "np:gp:add", "add", style="success")],
                    [make_button("⬅️ হোম মেনু", "np:home", "home", style="primary")],
                ]
                await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))
                return

            # If user manages exactly 1 group, jump DIRECTLY to Accounting or Admin Panel!
            if len(managed) == 1 and action in ("accounting", "adminpanel"):
                only_gid = int(managed[0]["group_chat_id"])
                target_act = "acct" if action == "accounting" else "admins"
                await self._handle_group_panel_callback(cq, user_id, f"np:gp:{target_act}:{only_gid}")
                return

            if action in ("accounting", "adminpanel"):
                title_lbl = "📊 হিসাব-নিকাশ — গ্রুপ বেছে নিন" if action == "accounting" else "🛡 Admin প্যানেল — গ্রুপ বেছে নিন"
                target_act = "acct" if action == "accounting" else "admins"
                r = RichText().line(title_lbl)
                rows = []
                for g in managed[:8]:
                    gid = int(g["group_chat_id"])
                    r.line(f"• {g['group_title']} [{g['role_label_bn']}] | ওনার: {g.get('owner_label') or 'সিঙ্ক হয়নি'}")
                    rows.append([make_button(f"{g['group_title']} ({g['role_label_bn']})", f"np:gp:{target_act}:{gid}", "stat" if target_act == "acct" else "shield", style="primary")])
                rows.append([make_button("⬅️ হোম মেনু", "np:home", "home", style="primary")])
                await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))
                return

            # "🏠 আমার গ্রুপসমূহ" list view
            r = RichText()
            r.line("🏠 আমার পরিচালিত গ্রুপসমূহ")
            rows = []
            for g in managed[:8]:
                gid = int(g["group_chat_id"])
                exp_s = str(g.get("expires_at") or ("Unclaimed" if g.get("needs_claim") else "Active"))[:10]
                owner_s = f" | ওনার: {g['owner_label']}" if g.get("owner_label") else ""
                r.line(
                    f"• {g['group_title']} [আপনার ভূমিকা: {g['role_label_bn']}]{owner_s}\n"
                    f"  প্ল্যান: {str(g['plan_code']).upper()} ({exp_s}) | চলমান ডিল: {g['active_deals_count']} | আজকের ফি: {g['today_fee_bdt']:.0f} টাকা"
                )
                first_row = [
                    make_button(f"প্যানেল খুলুন: {str(g['group_title'])[:14]}", f"np:gp:open:{gid}", "approve", style="success"),
                    make_button("হিসাব", f"np:gp:acct:{gid}", "stat", style="primary"),
                ]
                if g.get("needs_claim"):
                    rows.append([make_button(f"✅ সেটআপ/ক্লেইম করুন: {str(g['group_title'])[:16]}", f"np:gp:claim:{gid}", "approve", style="success")])
                rows.append(first_row)
                rows.append(
                    [
                        make_button("Admin", f"np:gp:admins:{gid}", "shield", style="primary"),
                        make_button("Settings", f"np:gp:settings:{gid}", "settings", style="primary"),
                    ]
                )
            rows.append([make_button("➕ নতুন গ্রুপ যুক্ত করুন", "np:gp:add", "add", style="success")])
            rows.append([make_button("⬅️ হোম মেনু", "np:home", "home", style="primary")])
            await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))
            return

        # 6. Per-Group Panel Views (server-side per-group authorization enforced!)
        if len(parts) > 3:
            try:
                gid = int(parts[3])
            except ValueError:
                return
            try:
                if action == "claim":
                    synced = await self._fetch_telegram_group_admins(gid)
                    bp: dict[str, Any] = {}
                    for a in synced:
                        if a.get("is_self"):
                            bp = {
                                "is_admin": True,
                                "can_delete_messages": bool(a.get("can_delete_messages")),
                                "can_restrict_members": bool(a.get("can_restrict_members")),
                                "can_pin_messages": bool(a.get("can_pin_messages")),
                            }
                    cl = await svc.claim_existing_group(
                        group_chat_id=gid,
                        actor_user_id=user_id,
                        synced_admins=synced or None,
                        bot_permissions=bp or None,
                    )
                    r = RichText()
                    r.line(f"✅ {cl['profile'].get('group_title') or 'গ্রুপ'} সফলভাবে যুক্ত ও সিঙ্ক হয়েছে!")
                    r.line(f"আপনার ভূমিকা: {cl['role'].upper()} | প্ল্যান: {str(cl['subscription']['plan_code']).upper()}")
                    await self.edit_ui(cq, r, InlineKeyboardMarkup([[make_button("🏠 কন্ট্রোল প্যানেল খুলুন", f"np:gp:open:{gid}", "approve", style="success")]]))
                    return

                if action == "open":
                    dash = await svc.get_group_panel_section(gid, user_id, "dashboard")
                    k = dash["kpis"]
                    role_bn = "Owner (Master)" if dash["role"] == "owner" else "Admin"
                    r = RichText()
                    r.line(f"🏠 {dash['group_title']} — কন্ট্রোল প্যানেল")
                    r.line(f"আপনার ভূমিকা: {role_bn} | প্ল্যান: {str(dash['plan'].get('plan_code') or 'trial').upper()} ({dash['plan'].get('status')})")
                    r.line(f"চলমান ডিল: {k['active_deals']} | সম্পন্ন: {k['completed_deals']} | ডিসপিউট: {k['disputed_deals']}")
                    r.line(f"হোল্ড টাকা: {k['held_amount_bdt']:.0f} ৳ | রিলিজড: {k['released_amount_bdt']:.0f} ৳ | মোট ফি: {k['total_fee_bdt']:.0f} ৳")
                    r.line(f"Telegram অ্যাডমিন: {k['telegram_admins_count']} | অনলাইন Escrow অ্যাডমিন: {k['escrow_admins_online']}")
                    rows = [
                        [
                            make_button("📊 হিসাব-নিকাশ", f"np:gp:acct:{gid}", "stat", style="primary"),
                            make_button("🛡 Admin ম্যানেজ", f"np:gp:admins:{gid}", "shield", style="primary"),
                        ],
                        [
                            make_button("📜 Rules ও AI", f"np:gp:rules:{gid}", "info", style="primary"),
                            make_button("⚙️ Settings", f"np:gp:settings:{gid}", "settings", style="primary"),
                        ],
                        [
                            make_button("🔄 ঠিক করেছি, আবার যাচাই করুন", f"np:gp:verify:{gid}", "ok", style="primary"),
                            make_button("🚀 গ্রুপ চালু করুন", f"np:gp:activate:{gid}", "approve", style="success"),
                        ],
                        [make_button("⬅️ আমার গ্রুপসমূহ", "np:gp:mygroups", "home", style="primary")],
                    ]
                    await self.edit_ui(cq, r, InlineKeyboardMarkup(rows))
                    return

                if action == "acct":
                    acct = await svc.get_group_accounting(gid, user_id)
                    r = RichText()
                    r.line(f"📊 হিসাব-নিকাশ (Group {gid})")
                    r.line(f"মোট ডিল: {acct['total_deals']} | সম্পন্ন: {acct['completed_deals']} | ডিসপিউট: {acct['disputed_deals']}")
                    r.line(f"হোল্ড টাকা: {acct['held_amount_bdt']:.0f} ৳ | রিলিজড: {acct['released_amount_bdt']:.0f} ৳")
                    r.line(f"মোট ফি আয়: {acct['total_fee_bdt']:.0f} ৳ (অ্যাডমিন শেয়ার: {acct['admin_fee_share_bdt']:.0f} ৳ | ওনার শেয়ার: {acct['owner_fee_share_bdt']:.0f} ৳)")
                    await self.edit_ui(cq, r, InlineKeyboardMarkup([[make_button("⬅️ গ্রুপ প্যানেল", f"np:gp:open:{gid}", "back", style="primary")]]))
                    return

                if action == "admins":
                    adm = await svc.get_group_panel_section(gid, user_id, "admins")
                    r = RichText()
                    r.line("🛡 গ্রুপ ওনার ও অ্যাডমিন তালিকা")
                    r.line(f"Telegram অ্যাডমিন ({len(adm['telegram_admins'])} জন):")
                    for a in adm["telegram_admins"][:10]:
                        lbl = f"@{a['username']}" if a.get("username") else str(a.get("display_name") or a.get("user_id"))
                        r.line(f"• {lbl} ({'Owner/Master' if a.get('is_owner') else 'Admin'})")
                    r.line(f"রেজিস্টার্ড Escrow অ্যাডমিন ({len(adm['escrow_admins'])} জন):")
                    if not adm["escrow_admins"]:
                        r.line("• এখনো কেউ Escrow অ্যাডমিন হিসেবে রেজিস্টার হননি। গ্রুপ ওনার স্বাভাবিক ভাষায় অ্যাড করতে পারবেন।")
                    for ea in adm["escrow_admins"][:10]:
                        r.line(f"• @{ea.get('username') or ea.get('telegram_user_id')} | ওয়ালেট: {ea.get('bkash_number') or ea.get('nagad_number') or 'সেট হয়নি'} | লিমিট: {ea.get('max_deal_amount')} ৳")
                    await self.edit_ui(cq, r, InlineKeyboardMarkup([[make_button("⬅️ গ্রুপ প্যানেল", f"np:gp:open:{gid}", "back", style="primary")]]))
                    return

                if action in ("rules", "settings"):
                    sec_name = "rules_agent" if action == "rules" else "settings"
                    sec = await svc.get_group_panel_section(gid, user_id, sec_name)
                    r = RichText()
                    if action == "rules":
                        r.line(f"📜 নিয়ম ও AI এজেন্ট (v{sec.get('rules_version', 1)})")
                        r.line(str(sec.get("rules_text") or "এখনো আলাদা নিয়ম যোগ করা হয়নি। গ্রুপে 'Nexa, mone rakho ...' বলে নিয়ম যোগ করতে পারবেন।"))
                    else:
                        r.line("⚙️ গ্রুপ সেটিংস")
                        r.line(f"ইনবক্স ডিল নীতি: {sec.get('inbox_deal_policy')}")
                        r.line(f"স্ট্যাটাস: {sec.get('onboarding_status')}")
                    await self.edit_ui(cq, r, InlineKeyboardMarkup([[make_button("⬅️ গ্রুপ প্যানেল", f"np:gp:open:{gid}", "back", style="primary")]]))
                    return

                if action == "verify":
                    synced = await self._fetch_telegram_group_admins(gid)
                    bp = {}
                    for a in synced:
                        if a.get("is_self"):
                            bp = {
                                "is_admin": True,
                                "can_delete_messages": bool(a.get("can_delete_messages")),
                                "can_restrict_members": bool(a.get("can_restrict_members")),
                                "can_pin_messages": bool(a.get("can_pin_messages")),
                            }
                    res = await svc.recheck_bot_permissions(group_chat_id=gid, actor_user_id=user_id, bot_permissions=bp)
                    r = RichText().line(res["message_bn"])
                    await self.edit_ui(cq, r, InlineKeyboardMarkup([[make_button("⬅️ গ্রুপ প্যানেল", f"np:gp:open:{gid}", "back", style="primary")]]))
                    return

                if action == "activate":
                    res = await svc.activate_group(group_chat_id=gid, actor_user_id=user_id, post_announcement=True)
                    r = RichText().line("✅ গ্রুপ সফলভাবে চালু হয়েছে!" if res.get("activated") else str(res.get("message_bn")))
                    if res.get("activated") and res.get("launch_announcement_bn"):
                        try:
                            await self.send_ui(gid, RichText().line(str(res["launch_announcement_bn"])))
                        except Exception:
                            pass
                    await self.edit_ui(cq, r, InlineKeyboardMarkup([[make_button("⬅️ গ্রুপ প্যানেল", f"np:gp:open:{gid}", "back", style="primary")]]))
                    return
            except Exception as exc:
                r = RichText().line(f"🚫 {exc}")
                await self.edit_ui(cq, r, InlineKeyboardMarkup([[make_button("⬅️ আমার গ্রুপসমূহ", "np:gp:mygroups", "home", style="primary")]]))
                return




