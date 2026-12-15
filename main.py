from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

# Ensure an event loop exists before importing Pyrogram/Kurigram
# (protects Python 3.14+ environments where no default loop is set yet).
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from pathlib import Path
from fastapi import FastAPI, HTTPException, status
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pyrogram import Client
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

from userbot import (
    CLIENT_APP_VERSION,
    CLIENT_DEVICE_MODEL,
    CLIENT_SYSTEM_VERSION,
    SupabaseStore,
    UserbotManager,
    get_env_config,
)
from webapp_api import (
    cleanup_webapp_logins,
    configure_webapp_runtime,
    router as webapp_router,
)
from admin_api import (
    configure_admin_runtime,
    router as admin_router,
)
from escrow_api import (
    configure_escrow_runtime,
    router as escrow_router,
)
from group_panel_api import (
    configure_group_panel_runtime,
    router as group_panel_router,
)

LOG_LEVEL_NAME = os.environ.get("LOG_LEVEL", "INFO").upper()
LOG_LEVEL = getattr(logging, LOG_LEVEL_NAME, logging.INFO)

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
if LOG_LEVEL > logging.DEBUG:
    logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)

logger = logging.getLogger("main")
logger.info("Logging initialized at level=%s", LOG_LEVEL_NAME)

PENDING_AUTH_TTL_SECONDS = 600.0  # 10 minutes


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class SendCodeRequest(BaseModel):
    phone_number: str = Field(..., min_length=5, examples=["+8801700000000"])


class ResendCodeRequest(BaseModel):
    auth_session_id: str = Field(..., min_length=1)


class VerifyOtpRequest(BaseModel):
    auth_session_id: str = Field(..., min_length=1)
    code: str = Field(..., min_length=3, max_length=12)


class Verify2FARequest(BaseModel):
    auth_session_id: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


# ---------------------------------------------------------------------------
# Stateful In-Memory Pending Auth Registry (10-Minute TTL)
# ---------------------------------------------------------------------------


@dataclass
class PendingAuth:
    client: Client
    phone_number: str
    phone_code_hash: str
    created_at: float


pending_auths: dict[str, PendingAuth] = {}

# Runtime singletons initialized in lifespan
config: dict[str, Any] = {}
scheduler: AsyncIOScheduler | None = None
db_store: SupabaseStore | None = None
userbot_manager: UserbotManager | None = None
redis_cache: Any = None
nexapilot_bot: Any = None
migration_report: Any = None
data_transfer_report: Any = None


def _enum_name(val: Any) -> str | None:
    if val is None:
        return None
    return getattr(val, "name", str(val))


def _flood_wait_seconds(exc: Exception) -> int:
    return int(getattr(exc, "seconds", None) or getattr(exc, "value", 0) or 0)


async def _safe_disconnect(client: Client) -> None:
    try:
        if getattr(client, "is_connected", False):
            await client.disconnect()
    except Exception as exc:
        logger.warning("Error disconnecting temporary auth client: %s", exc)


async def cleanup_expired_pending_auths() -> None:
    """Disconnect and purge temporary auth clients older than 10 minutes."""
    now = time.monotonic()
    expired_ids = [
        sid
        for sid, entry in list(pending_auths.items())
        if now - entry.created_at > PENDING_AUTH_TTL_SECONDS
    ]
    for sid in expired_ids:
        entry = pending_auths.pop(sid, None)
        if entry is not None:
            await _safe_disconnect(entry.client)
            logger.info("Cleaned up expired pending auth session %s.", sid)
    if nexapilot_bot is not None:
        await nexapilot_bot.cleanup_expired_logins()
    await cleanup_webapp_logins()


async def _get_valid_pending_auth(auth_session_id: str) -> PendingAuth:
    entry = pending_auths.get(auth_session_id)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Auth session not found or expired. Please start again with /auth/send-code.",
        )
    if time.monotonic() - entry.created_at > PENDING_AUTH_TTL_SECONDS:
        pending_auths.pop(auth_session_id, None)
        await _safe_disconnect(entry.client)
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Auth session expired (10-minute TTL). Please request a new code.",
        )
    return entry


async def _finalize_login(auth_session_id: str, entry: PendingAuth) -> dict[str, Any]:
    """Export session_string, persist to Supabase, tear down temp client, and start live userbot."""
    assert db_store is not None and userbot_manager is not None

    try:
        session_string = await entry.client.export_session_string()
        me = await entry.client.get_me()

        await db_store.upsert_user_session(
            telegram_user_id=me.id,
            phone_number=entry.phone_number,
            username=me.username,
            session_string=session_string,
            is_active=True,
        )

        pending_auths.pop(auth_session_id, None)
        await _safe_disconnect(entry.client)

        await userbot_manager.start_client(
            me.id,
            session_string,
            notify_connected=True,
            is_new_login=True,
            source="user_sessions",
            username=me.username,
        )
    except (FloodWait, FloodPremiumWait) as exc:
        wait_s = _flood_wait_seconds(exc)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Telegram rate limit hit. Retry after {wait_s} seconds.",
        ) from exc
    except RPCError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Telegram RPC error during login finalization: {exc}",
        ) from exc
    finally:
        pending_auths.pop(auth_session_id, None)
        await _safe_disconnect(entry.client)

    logger.info("Authenticated and started userbot for user_id=%s (@%s)", me.id, me.username)

    return {
        "status": "authenticated",
        "telegram_user_id": me.id,
        "username": me.username,
    }


# ---------------------------------------------------------------------------
# FastAPI Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global config, scheduler, db_store, userbot_manager, redis_cache, nexapilot_bot

    config = get_env_config()
    tz = config["timezone"]

    from redis_cache import RedisCache

    redis_cache = RedisCache()
    try:
        await redis_cache.connect()
    except Exception as exc:
        logger.warning("Redis connection failed during startup (continuing without cache): %s", exc)

    scheduler = AsyncIOScheduler(timezone=tz)
    db_store = SupabaseStore(config["supabase_url"], config["supabase_key"])
    userbot_manager = UserbotManager(
        db=db_store,
        scheduler=scheduler,
        api_id=config["api_id"],
        api_hash=config["api_hash"],
        tz=tz,
        cache=redis_cache,
    )

    scheduler.start()
    scheduler.add_job(
        cleanup_expired_pending_auths,
        trigger=IntervalTrigger(seconds=60, timezone=tz),
        id="pending_auth_ttl_cleanup",
        replace_existing=True,
    )

    from ai_proxy_pool import AIProxyPool
    from agent_engine import NexaAgentEngine
    from agent_scheduler import UniversalAgentScheduler
    from db_migrator import run_startup_migrations

    global migration_report, data_transfer_report
    migration_report = await run_startup_migrations(
        base_dir=Path(__file__).resolve().parent,
        db_store=db_store,
    )

    if os.environ.get("RUN_DATA_TRANSFER", "").strip().lower() in ("1", "true", "yes"):
        try:
            from tools.transfer_supabase import format_report_text, run_transfer_from_env

            data_transfer_report = await run_transfer_from_env()
            logger.info("\n%s", format_report_text(data_transfer_report))
        except Exception as exc:
            logger.error("[DATA_TRANSFER] Startup transfer hook failed safely: %s", exc)

    escrow_service: Any = None
    moderation_service: Any = None
    if migration_report.escrow_ready:
        from escrow_store import SupabaseEscrowStore
        from group_moderation import GroupModerationService
        from escrow_service import EscrowService

        escrow_store = SupabaseEscrowStore(db_store)
        moderation_service = GroupModerationService(escrow_store)
        escrow_service = EscrowService(
            escrow_store,
            scammer_checker=moderation_service.check_scammer,
        )
    else:
        logger.warning(
            "[MIGRATIONS] Escrow & Group Management safely DISABLED because required tables are missing: %s",
            migration_report.missing_escrow_tables,
        )

    ai_proxy_pool = AIProxyPool(cache=redis_cache)
    agent_engine = NexaAgentEngine(
        db=db_store,
        cache=redis_cache,
        manager=userbot_manager,
        proxy_pool=ai_proxy_pool,
        bot=None,
        escrow_service=escrow_service,
        moderation_service=moderation_service,
    )
    agent_scheduler = UniversalAgentScheduler(
        db=db_store,
        cache=redis_cache,
        manager=userbot_manager,
        scheduler=scheduler,
        agent_engine=agent_engine,
        default_tz=str(tz) if tz else "Asia/Dhaka",
    )
    agent_engine.set_agent_scheduler(agent_scheduler)
    userbot_manager.set_agent_engine(agent_engine)
    userbot_manager.set_agent_scheduler(agent_scheduler)
    logger.info("AI Proxy Pool initialized with %d proxy server(s).", len(ai_proxy_pool.nodes))

    # Start ftmgram controller bot BEFORE restoring userbots so revocation alerts deliver immediately
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    if bot_token:
        try:
            from bot import NexaPilotBot

            nexapilot_bot = NexaPilotBot(
                bot_token=bot_token,
                api_id=config["api_id"],
                api_hash=config["api_hash"],
                db=db_store,
                manager=userbot_manager,
                cache=redis_cache,
                agent_engine=agent_engine,
                escrow_service=escrow_service,
                moderation_service=moderation_service,
            )
            await nexapilot_bot.start()
            userbot_manager.set_bot(nexapilot_bot)
            agent_engine.set_bot(nexapilot_bot)
        except Exception as exc:
            logger.exception("Failed to start NexaPilot ftmgram bot: %s", exc)
            nexapilot_bot = None
    else:
        logger.info("BOT_TOKEN not set; running userbot backend without NexaPilot bot.")

    configure_webapp_runtime(
        db=db_store,
        cache=redis_cache,
        manager=userbot_manager,
        bot=nexapilot_bot,
        api_id=config["api_id"],
        api_hash=config["api_hash"],
        agent_engine=agent_engine,
    )
    configure_admin_runtime(
        db=db_store,
        cache=redis_cache,
        manager=userbot_manager,
        bot=nexapilot_bot,
        proxy_pool=ai_proxy_pool,
    )
    configure_escrow_runtime(
        escrow_service=escrow_service,
        moderation_service=moderation_service,
        bot=nexapilot_bot,
    )
    if escrow_service is not None and moderation_service is not None:
        from group_panel_service import GroupPanelService

        group_panel_service = GroupPanelService(
            escrow_service=escrow_service,
            moderation_service=moderation_service,
            group_agent=getattr(nexapilot_bot, "_group_agent", None),
            notifier=getattr(nexapilot_bot, "_admin_notifier", None),
            bot_username=getattr(nexapilot_bot, "bot_username", "") or "NexaPilotAppBot",
        )
        if nexapilot_bot is not None:
            nexapilot_bot._group_panel_service = group_panel_service
        configure_group_panel_runtime(
            panel_service=group_panel_service,
            group_agent=getattr(nexapilot_bot, "_group_agent", None),
            bot=nexapilot_bot,
        )

    if escrow_service is not None and moderation_service is not None:
        async def _escrow_and_moderation_tick() -> None:
            try:
                reassigned = await escrow_service.check_expired_admin_offers()
                if reassigned and nexapilot_bot is not None and nexapilot_bot.is_running:
                    for item in reassigned:
                        await nexapilot_bot.notify_escrow_offer_update(item)
            except Exception as exc:
                logger.debug("Escrow offer timeout check error: %s", exc)
            try:
                unmute_cb = (
                    nexapilot_bot.telegram_unmute_user
                    if nexapilot_bot is not None and nexapilot_bot.is_running
                    else None
                )
                await moderation_service.process_expired_mutes(unmute_callback=unmute_cb)
            except Exception as exc:
                logger.debug("Auto-unmute check error: %s", exc)

        scheduler.add_job(
            _escrow_and_moderation_tick,
            trigger=IntervalTrigger(seconds=60, timezone=tz),
            id="escrow_and_moderation_tick",
            replace_existing=True,
        )

    async def _restore_userbots_background() -> None:
        """Restore Kurigram sessions, schedules, campaigns & agent tasks without blocking Uvicorn port binding."""
        assert userbot_manager is not None
        try:
            logger.info("Background userbot restoration started...")
            await userbot_manager.start_all_sessions()
            try:
                await userbot_manager.reload_scheduled_posts()
            except Exception as exc:
                logger.exception("Failed to reload scheduled posts during startup: %s", exc)
            try:
                await userbot_manager.reload_campaigns()
            except Exception as exc:
                logger.exception("Failed to reload campaigns during startup: %s", exc)
            try:
                await userbot_manager.reload_agent_scheduled_tasks()
            except Exception as exc:
                logger.exception("Failed to reload AI agent scheduled tasks during startup: %s", exc)
            try:
                await agent_scheduler.reload_all_active_jobs()
            except Exception as exc:
                logger.exception("Failed to reload Universal Agent Jobs during startup: %s", exc)
            await userbot_manager.flush_pending_revoked_notifications()
            logger.info("Background userbot restoration complete.")
        except asyncio.CancelledError:
            logger.info("Background userbot restoration cancelled during shutdown.")
            raise
        except Exception as exc:
            logger.exception("Unhandled error in background userbot restoration: %s", exc)

    startup_restore_task = asyncio.create_task(
        _restore_userbots_background(),
        name="restore_userbots_background",
    )

    logger.info(
        "NexaPilot Server ready — binding HTTP port immediately while userbots restore in background."
    )

    try:
        yield
    finally:
        logger.info("Shutting down NexaPilot Userbot Automation Server...")
        if not startup_restore_task.done():
            startup_restore_task.cancel()
            try:
                await startup_restore_task
            except (asyncio.CancelledError, Exception):
                pass

        await cleanup_webapp_logins(force_all=True)

        if nexapilot_bot is not None:
            await nexapilot_bot.stop()
            nexapilot_bot = None

        for sid in list(pending_auths.keys()):
            entry = pending_auths.pop(sid, None)
            if entry is not None:
                await _safe_disconnect(entry.client)

        if scheduler is not None and scheduler.running:
            scheduler.shutdown(wait=False)

        if userbot_manager is not None:
            await userbot_manager.stop_all_clients()

        await ai_proxy_pool.close()

        if redis_cache is not None:
            await redis_cache.close()
            redis_cache = None
        logger.info("Shutdown complete.")


app = FastAPI(
    title="NexaPilot — Telegram Userbot Automation Server",
    version="2.4.0",
    lifespan=lifespan,
)

# Mount NexaPilot Mini App API, Zero-Trust Admin API & static SPA (/app)
app.include_router(webapp_router)
app.include_router(admin_router)
app.include_router(escrow_router)
app.include_router(group_panel_router)


@app.middleware("http")
async def disable_miniapp_webview_cache(request: Any, call_next: Any):
    response = await call_next(request)
    if request.url.path.startswith("/app"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"


@app.get("/app", include_in_schema=False)
async def redirect_mini_app_slash() -> RedirectResponse:
    return RedirectResponse(url="/app/")


if WEBAPP_DIR.is_dir():
    app.mount("/app", StaticFiles(directory=str(WEBAPP_DIR), html=True), name="nexapilot_webapp")


# ---------------------------------------------------------------------------
# Health & Status Endpoints
# ---------------------------------------------------------------------------


@app.get("/health")
async def health_check() -> dict[str, Any]:
    count = len(userbot_manager.active_clients) if userbot_manager else 0
    by_source = {"user_sessions": 0, "manual_sessions": 0}
    running_campaigns = 0
    if userbot_manager:
        for uid in userbot_manager.active_clients:
            meta = userbot_manager.session_metadata.get(uid, {})
            src = meta.get("source", "user_sessions")
            if src == "manual_sessions":
                by_source["manual_sessions"] += 1
            else:
                by_source["user_sessions"] += 1
        running_campaigns = sum(
            1 for _, task in userbot_manager._campaign_tasks.values() if not task.done()
        )
    return {
        "status": "ok",
        "bot_running": bool(nexapilot_bot and nexapilot_bot.is_running),
        "redis_connected": bool(redis_cache and redis_cache.is_connected),
        "active_clients": count,
        "active_by_source": by_source,
        "running_campaigns": running_campaigns,
        "pending_auths": len(pending_auths),
        "migrations": migration_report.to_health_dict() if migration_report is not None else None,
        "data_transfer": data_transfer_report.to_summary_dict() if data_transfer_report is not None else None,
    }


@app.get("/sessions")
async def list_active_sessions() -> dict[str, Any]:
    """Return active in-memory userbot sessions (never exposes session_string)."""
    if not userbot_manager:
        return {"active_clients": 0, "sessions": []}
    items = []
    for uid, client in userbot_manager.active_clients.items():
        meta = userbot_manager.session_metadata.get(uid, {})
        items.append(
            {
                "telegram_user_id": uid,
                "username": meta.get("username"),
                "source": meta.get("source", "user_sessions"),
                "label": meta.get("label"),
                "is_connected": bool(getattr(client, "is_connected", False)),
            }
        )
    return {"active_clients": len(items), "sessions": items}


# ---------------------------------------------------------------------------
# Multi-Step Telegram Authentication API
# ---------------------------------------------------------------------------


@app.post("/auth/send-code")
async def auth_send_code(payload: SendCodeRequest) -> dict[str, Any]:
    phone = payload.phone_number.strip()
    temp_uuid = uuid.uuid4().hex
    temp_client = Client(
        name=f"temp_{temp_uuid}",
        api_id=config["api_id"],
        api_hash=config["api_hash"],
        in_memory=True,
        sleep_threshold=30,
        device_model=CLIENT_DEVICE_MODEL,
        system_version=CLIENT_SYSTEM_VERSION,
        app_version=CLIENT_APP_VERSION,
    )

    try:
        await temp_client.connect()
        sent_code = await temp_client.send_code(phone)
    except (FloodWait, FloodPremiumWait) as exc:
        await _safe_disconnect(temp_client)
        wait_s = _flood_wait_seconds(exc)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Telegram rate limit hit. Retry after {wait_s} seconds.",
        ) from exc
    except PhoneNumberFlood as exc:
        await _safe_disconnect(temp_client)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many OTP attempts for this phone number. Wait before requesting again.",
        ) from exc
    except PhoneNumberInvalid as exc:
        await _safe_disconnect(temp_client)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid phone number format. Include country code (e.g. +8801700000000).",
        ) from exc
    except PhoneNumberBanned as exc:
        await _safe_disconnect(temp_client)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This phone number is banned by Telegram.",
        ) from exc
    except BadRequest as exc:
        await _safe_disconnect(temp_client)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Telegram rejected send_code request: {exc}",
        ) from exc
    except RPCError as exc:
        await _safe_disconnect(temp_client)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Telegram RPC error: {exc}",
        ) from exc
    except Exception as exc:
        await _safe_disconnect(temp_client)
        logger.exception("Unexpected error in /auth/send-code: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to initiate Telegram login.",
        ) from exc

    auth_session_id = str(uuid.uuid4())
    pending_auths[auth_session_id] = PendingAuth(
        client=temp_client,
        phone_number=phone,
        phone_code_hash=sent_code.phone_code_hash,
        created_at=time.monotonic(),
    )

    delivery_type = _enum_name(getattr(sent_code, "type", None))
    next_type = _enum_name(getattr(sent_code, "next_type", None))
    timeout = getattr(sent_code, "timeout", None)

    logger.info(
        "[AUTH] Sent OTP for phone=%s...%s | session=%s | delivery=%s | next_type=%s | timeout=%s",
        phone[:4],
        phone[-3:],
        auth_session_id,
        delivery_type,
        next_type,
        timeout,
    )

    return {
        "status": "code_sent",
        "auth_session_id": auth_session_id,
        "code_delivery_type": delivery_type,
        "next_type": next_type,
        "timeout": timeout,
        "next_step": "/auth/verify-otp",
    }


@app.post("/auth/resend-code")
async def auth_resend_code(payload: ResendCodeRequest) -> dict[str, Any]:
    """Request Telegram to resend the OTP using its next delivery method (e.g. SMS/call)."""
    entry = await _get_valid_pending_auth(payload.auth_session_id)

    try:
        sent_code = await entry.client.resend_code(
            phone_number=entry.phone_number,
            phone_code_hash=entry.phone_code_hash,
        )
    except (FloodWait, FloodPremiumWait) as exc:
        wait_s = _flood_wait_seconds(exc)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Telegram rate limit hit. Retry after {wait_s} seconds.",
        ) from exc
    except PhoneCodeExpired as exc:
        pending_auths.pop(payload.auth_session_id, None)
        await _safe_disconnect(entry.client)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OTP session expired. Start again with /auth/send-code.",
        ) from exc
    except BadRequest as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Telegram rejected resend_code: {exc}",
        ) from exc
    except RPCError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Telegram RPC error: {exc}",
        ) from exc

    entry.phone_code_hash = sent_code.phone_code_hash
    entry.created_at = time.monotonic()

    delivery_type = _enum_name(getattr(sent_code, "type", None))
    next_type = _enum_name(getattr(sent_code, "next_type", None))
    timeout = getattr(sent_code, "timeout", None)

    logger.info(
        "[AUTH] Resent OTP for session=%s | delivery=%s | next_type=%s | timeout=%s",
        payload.auth_session_id,
        delivery_type,
        next_type,
        timeout,
    )

    return {
        "status": "code_resent",
        "auth_session_id": payload.auth_session_id,
        "code_delivery_type": delivery_type,
        "next_type": next_type,
        "timeout": timeout,
        "next_step": "/auth/verify-otp",
    }


@app.post("/auth/cancel")
async def auth_cancel(payload: ResendCodeRequest) -> dict[str, Any]:
    """Cancel and disconnect an in-progress auth session."""
    entry = pending_auths.pop(payload.auth_session_id, None)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Auth session not found.",
        )
    await _safe_disconnect(entry.client)
    logger.info("[AUTH] Cancelled pending auth session %s", payload.auth_session_id)
    return {"status": "cancelled", "auth_session_id": payload.auth_session_id}


@app.post("/auth/verify-otp")
async def auth_verify_otp(payload: VerifyOtpRequest) -> dict[str, Any]:
    entry = await _get_valid_pending_auth(payload.auth_session_id)
    code = payload.code.strip().replace("-", "").replace(" ", "")

    try:
        await entry.client.sign_in(
            phone_number=entry.phone_number,
            phone_code_hash=entry.phone_code_hash,
            phone_code=code,
        )
    except SessionPasswordNeeded:
        entry.created_at = time.monotonic()
        logger.info("[AUTH] 2FA required for session=%s", payload.auth_session_id)
        return {
            "status": "2fa_required",
            "auth_session_id": payload.auth_session_id,
            "next_step": "/auth/verify-2fa",
        }
    except (PhoneCodeInvalid, PhoneCodeEmpty) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid OTP code. Please check the code and try again.",
        ) from exc
    except PhoneCodeExpired as exc:
        pending_auths.pop(payload.auth_session_id, None)
        await _safe_disconnect(entry.client)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OTP code has expired. Please request a new code via /auth/send-code.",
        ) from exc
    except (FloodWait, FloodPremiumWait) as exc:
        wait_s = _flood_wait_seconds(exc)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Telegram rate limit hit. Retry after {wait_s} seconds.",
        ) from exc
    except BadRequest as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Telegram sign_in failed: {exc}",
        ) from exc
    except RPCError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Telegram RPC error: {exc}",
        ) from exc

    return await _finalize_login(payload.auth_session_id, entry)


@app.post("/auth/verify-2fa")
async def auth_verify_2fa(payload: Verify2FARequest) -> dict[str, Any]:
    entry = await _get_valid_pending_auth(payload.auth_session_id)

    try:
        await entry.client.check_password(password=payload.password)
    except PasswordHashInvalid as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid 2FA password. Please try again.",
        ) from exc
    except (FloodWait, FloodPremiumWait) as exc:
        wait_s = _flood_wait_seconds(exc)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Telegram rate limit hit. Retry after {wait_s} seconds.",
        ) from exc
    except BadRequest as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Telegram 2FA verification failed: {exc}",
        ) from exc
    except RPCError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Telegram RPC error: {exc}",
        ) from exc

    return await _finalize_login(payload.auth_session_id, entry)
