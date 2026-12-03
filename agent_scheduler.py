from __future__ import annotations

import asyncio
import logging
import random
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from pyrogram.enums import ChatType
from pyrogram.errors import (
    AuthKeyDuplicated,
    AuthKeyUnregistered,
    FloodPremiumWait,
    FloodWait,
    RPCError,
    SessionExpired,
    SessionRevoked,
    UserDeactivated,
    UserDeactivatedBan,
)

from dynamic_config import get_all_settings
from entitlements import get_user_entitlement, is_user_plan_active, parse_iso_utc

logger = logging.getLogger("nexapilot.agent_scheduler")

DEFAULT_TIMEZONE = "Asia/Dhaka"

DEAD_SESSION_ERRORS = (
    AuthKeyUnregistered,
    AuthKeyDuplicated,
    SessionRevoked,
    SessionExpired,
    UserDeactivated,
    UserDeactivatedBan,
)

# Deterministic tools permitted in `direct_tool` scheduled mode (ZERO LLM/proxy cost)
ALLOWED_DIRECT_TOOLS: set[str] = {
    "copy_or_forward_message",
    "send_group_message",
    "send_private_message",
    "post_channel_message",
    "send_media_message",
    "start_or_message_bot",
    "click_inline_button",
    "click_reply_button",
    "react_to_message",
    "read_chat_messages",
    "deliver_message_to_owner",
}

# Static permission requirements for direct tools (chat-type-dependent tools are checked dynamically too)
DIRECT_TOOL_REQUIRED_PERM: dict[str, str] = {
    "send_group_message": "perm_post_groups",
    "send_private_message": "perm_send_private",
    "post_channel_message": "perm_post_channels",
    "start_or_message_bot": "perm_manage_account",
    "click_inline_button": "perm_manage_account",
    "click_reply_button": "perm_manage_account",
    "react_to_message": "perm_react",
    "read_chat_messages": "perm_manage_account",
    "deliver_message_to_owner": "perm_manage_account",
}


def _flood_wait_seconds(exc: Exception) -> int:
    return int(getattr(exc, "seconds", None) or getattr(exc, "value", 0) or 0)


def _safe_zoneinfo(tz_name: str | None) -> ZoneInfo:
    name = str(tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(DEFAULT_TIMEZONE)


def _parse_daily_hhmm(daily_time: str | None) -> tuple[int, int]:
    raw = str(daily_time or "").strip()
    if ":" not in raw:
        raise ValueError("daily_time must be in 'HH:MM' 24-hour format (e.g. '09:30' or '22:00').")
    hh_s, mm_s = raw.split(":", 1)
    hh, mm = int(hh_s.strip()), int(mm_s.strip())
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError("daily_time hour must be 00-23 and minute must be 00-59.")
    return hh, mm


def format_job_schedule_label(job: dict[str, Any]) -> str:
    stype = str(job.get("schedule_type") or "interval").lower()
    if stype == "interval":
        mins = int(job.get("interval_minutes") or 10)
        if mins % 60 == 0 and mins >= 60:
            hrs = mins // 60
            return f"Every {hrs}h"
        return f"Every {mins}m"
    if stype == "daily":
        return f"Daily {job.get('daily_time') or '09:00'}"
    if stype == "once":
        run_at = parse_iso_utc(job.get("run_at"))
        if run_at:
            tz = _safe_zoneinfo(job.get("timezone"))
            return f"Once {run_at.astimezone(tz).strftime('%b %d %H:%M')}"
        return "Once"
    return stype


class UniversalAgentScheduler:
    """
    Universal Recurring & Scheduled Automation Engine (`agent_jobs`).
    - Supports zero-token `direct_tool` routines (direct forward, group/channel/private post,
      bot click, react, etc.) AND bounded `ai_task` routines (Owner-Mode Agent prompt).
    - Enforces plan expiry, live agent permissions, safe stagger delays, quotas,
      Redis caching (`np:u:{user_id}:agent_jobs`), and dead-session/FloodWait resilience.
    """

    def __init__(
        self,
        *,
        db: Any,
        cache: Any | None,
        manager: Any,
        scheduler: Any,
        agent_engine: Any,
        default_tz: str = DEFAULT_TIMEZONE,
    ) -> None:
        self.db = db
        self.cache = cache
        self.manager = manager
        self.scheduler = scheduler
        self.agent_engine = agent_engine
        self.default_tz = default_tz or DEFAULT_TIMEZONE
        # Per-job execution lock so overlapping ticks never collide
        self._job_locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def _aps_id(job_id: str) -> str:
        return f"agent_job_{job_id}"

    @staticmethod
    def _new_job_id() -> str:
        return f"JOB-{uuid.uuid4().hex[:6].upper()}"

    async def _invalidate_cache(self, owner_user_id: int) -> None:
        if self.cache is not None:
            try:
                await self.cache.invalidate_user_cache(int(owner_user_id), ("agent_jobs",))
            except Exception:
                pass

    def _remove_aps_job(self, job_id: str) -> None:
        if self.scheduler is None:
            return
        aps_id = self._aps_id(job_id)
        try:
            if self.scheduler.get_job(aps_id) is not None:
                self.scheduler.remove_job(aps_id)
        except Exception:
            pass

    def _get_aps_next_run_iso(self, job_id: str) -> str | None:
        if self.scheduler is None:
            return None
        try:
            j = self.scheduler.get_job(self._aps_id(job_id))
            if j is not None and j.next_run_time is not None:
                return j.next_run_time.astimezone(timezone.utc).isoformat()
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------
    # Quota & Validation Helpers
    # ------------------------------------------------------------------

    async def _get_user_max_jobs(self, owner_user_id: int) -> tuple[int, dict[str, Any], dict[str, Any]]:
        ent = await get_user_entitlement(self.db, self.cache, owner_user_id)
        settings = await get_all_settings(self.db, self.cache)
        if ent.get("is_admin"):
            return 999, ent, settings
        if ent.get("is_banned") or not ent.get("is_active") or not ent.get("can_use_agent_task"):
            return 0, ent, settings
        plan = str(ent.get("effective_plan") or "none").lower()
        if plan == "unlimited":
            return 999, ent, settings
        if plan == "ultra":
            return max(1, int(settings.get("ULTRA_MAX_AGENT_JOBS", 30))), ent, settings
        if plan == "premium":
            return max(1, int(settings.get("PREMIUM_MAX_AGENT_JOBS", 10))), ent, settings
        if plan == "trial":
            return max(1, int(settings.get("TRIAL_MAX_AGENT_JOBS", 2))), ent, settings
        return 0, ent, settings

    # ------------------------------------------------------------------
    # APScheduler Registration
    # ------------------------------------------------------------------

    def _register_aps_job(
        self,
        job_row: dict[str, Any],
        *,
        start_immediately: bool = False,
        initial_delay_minutes: int | None = None,
    ) -> str | None:
        """Register an active `agent_jobs` row in APScheduler and return next_run_at ISO."""
        if self.scheduler is None:
            return None
        job_id = str(job_row["id"])
        stype = str(job_row.get("schedule_type") or "interval").lower()
        tz_name = str(job_row.get("timezone") or self.default_tz)
        now = datetime.now(timezone.utc)

        trigger: Any = None
        if stype == "interval":
            interval_min = max(1, int(job_row.get("interval_minutes") or 10))
            if start_immediately:
                start_dt = now + timedelta(seconds=2)
            elif initial_delay_minutes is not None and int(initial_delay_minutes) > 0:
                start_dt = now + timedelta(minutes=int(initial_delay_minutes))
            else:
                # Respect existing future next_run_at on server restart, otherwise wait one full interval
                existing_next = parse_iso_utc(job_row.get("next_run_at"))
                if existing_next is not None and existing_next > now:
                    start_dt = existing_next
                else:
                    start_dt = now + timedelta(minutes=interval_min)
            trigger = IntervalTrigger(
                minutes=interval_min,
                start_date=start_dt,
                timezone=timezone.utc,
            )
        elif stype == "once":
            run_dt = parse_iso_utc(job_row.get("run_at"))
            if run_dt is None:
                return None
            if run_dt <= now:
                run_dt = now + timedelta(seconds=3)
            trigger = DateTrigger(run_date=run_dt, timezone=timezone.utc)
        elif stype == "daily":
            hh, mm = _parse_daily_hhmm(job_row.get("daily_time"))
            trigger = CronTrigger(hour=hh, minute=mm, timezone=_safe_zoneinfo(tz_name))
        else:
            raise ValueError(f"Unsupported schedule_type: {stype}")

        aps_job = self.scheduler.add_job(
            self._execute_job_tick,
            trigger=trigger,
            args=[job_id],
            id=self._aps_id(job_id),
            replace_existing=True,
            misfire_grace_time=300,
            max_instances=1,
            coalesce=True,
        )
        if aps_job is not None and aps_job.next_run_time is not None:
            return aps_job.next_run_time.astimezone(timezone.utc).isoformat()
        return None

    # ------------------------------------------------------------------
    # Non-Blocking Startup Reload
    # ------------------------------------------------------------------

    async def reload_all_active_jobs(self) -> int:
        """Load all `status='active'` rows from `agent_jobs` and schedule them in APScheduler."""
        rows = await self.db.list_all_active_agent_jobs()
        if not rows:
            return 0
        now = datetime.now(timezone.utc)
        loaded = 0
        for row in rows:
            job_id = str(row.get("id") or "")
            owner_id = int(row.get("owner_user_id") or 0)
            if not job_id or not owner_id:
                continue
            try:
                if not await is_user_plan_active(self.db, self.cache, owner_id, feature="agent_task"):
                    await self.db.update_agent_job(
                        job_id,
                        {
                            "status": "paused",
                            "last_status": "paused_expired",
                            "last_error": "Plan expired or account suspended",
                            "next_run_at": None,
                        },
                        owner_user_id=owner_id,
                    )
                    await self._invalidate_cache(owner_id)
                    continue

                if str(row.get("schedule_type") or "").lower() == "once":
                    run_dt = parse_iso_utc(row.get("run_at"))
                    if run_dt is not None and run_dt < now - timedelta(minutes=15):
                        await self.db.update_agent_job(
                            job_id,
                            {
                                "status": "stopped",
                                "last_status": "error",
                                "last_error": "Missed one-time run window during downtime",
                                "next_run_at": None,
                            },
                            owner_user_id=owner_id,
                        )
                        await self._invalidate_cache(owner_id)
                        continue

                next_iso = self._register_aps_job(row, start_immediately=False)
                if next_iso and next_iso != row.get("next_run_at"):
                    await self.db.update_agent_job(
                        job_id,
                        {"next_run_at": next_iso},
                        owner_user_id=owner_id,
                    )
                loaded += 1
            except Exception as exc:
                logger.warning("Skipping invalid agent_job %s during startup reload: %s", job_id, exc)
        if loaded:
            logger.info("Reloaded %d active Universal Agent Job(s) into APScheduler.", loaded)
        return loaded

    # ------------------------------------------------------------------
    # Public CRUD / Control Methods (used by Agent Tools, Mini App, Bot)
    # ------------------------------------------------------------------

    async def list_user_jobs(
        self, owner_user_id: int, *, status: str = "all", force_fresh: bool = False
    ) -> list[dict[str, Any]]:
        all_jobs: list[dict[str, Any]] | None = None
        if self.cache is not None and not force_fresh:
            cached = await self.cache.get_user_cache(owner_user_id, "agent_jobs")
            if isinstance(cached, list):
                all_jobs = cached
        if all_jobs is None:
            all_jobs = await self.db.list_agent_jobs(owner_user_id, status="all")
            if self.cache is not None:
                await self.cache.set_user_cache(owner_user_id, "agent_jobs", all_jobs, ttl=120)

        # Hydrate live next_run_at from APScheduler for active jobs
        enriched: list[dict[str, Any]] = []
        for row in all_jobs:
            item = dict(row)
            if item.get("status") == "active":
                live_next = self._get_aps_next_run_iso(str(item["id"]))
                if live_next:
                    item["next_run_at"] = live_next
            item["schedule_label"] = format_job_schedule_label(item)
            if status == "all" or item.get("status") == status:
                enriched.append(item)
        return enriched

    async def create_job(
        self,
        *,
        owner_user_id: int,
        title: str,
        execution_mode: str,
        schedule_type: str,
        interval_minutes: int | None = None,
        delay_minutes: int | None = None,
        run_at_iso: str | None = None,
        daily_time: str | None = None,
        tz_name: str | None = None,
        start_immediately: bool = False,
        initial_delay_minutes: int | None = None,
        max_runs: int | None = None,
        tool_name: str | None = None,
        tool_args: dict[str, Any] | None = None,
        ai_instruction: str | None = None,
        notify_owner: bool | None = None,
    ) -> dict[str, Any]:
        from agent_engine import parse_telegram_post_link

        max_jobs, ent, settings = await self._get_user_max_jobs(owner_user_id)
        if max_jobs <= 0:
            return {
                "ok": False,
                "error": "PLAN_REQUIRED",
                "message": "An active Trial, Premium, or Ultra plan is required to create scheduled jobs.",
            }

        existing = await self.db.list_agent_jobs(owner_user_id, status="active")
        if len(existing) >= max_jobs:
            return {
                "ok": False,
                "error": "JOB_QUOTA_REACHED",
                "message": f"Active scheduled job limit reached ({len(existing)}/{max_jobs}). Pause or delete an existing job first.",
            }

        mode = str(execution_mode or "direct_tool").strip().lower()
        if mode not in ("direct_tool", "ai_task"):
            return {"ok": False, "error": "INVALID_MODE", "message": "execution_mode must be 'direct_tool' or 'ai_task'."}

        stype = str(schedule_type or "interval").strip().lower()
        if stype not in ("interval", "once", "daily"):
            return {"ok": False, "error": "INVALID_SCHEDULE", "message": "schedule_type must be 'interval', 'once', or 'daily'."}

        cfg = await self.agent_engine.get_config(owner_user_id, force_fresh=True)
        clean_tool_name: str | None = None
        clean_tool_args: dict[str, Any] = dict(tool_args or {})
        clean_ai_instruction: str | None = None

        if mode == "direct_tool":
            clean_tool_name = str(tool_name or "").strip()
            if clean_tool_name not in ALLOWED_DIRECT_TOOLS:
                return {
                    "ok": False,
                    "error": "UNSUPPORTED_DIRECT_TOOL",
                    "message": f"Tool '{clean_tool_name}' is not supported in direct_tool mode. Supported: {', '.join(sorted(ALLOWED_DIRECT_TOOLS))}.",
                }
            # Normalize post_link if provided for copy_or_forward_message / deliver_message_to_owner / read_chat_messages
            if clean_tool_name == "copy_or_forward_message":
                src_raw = clean_tool_args.get("post_link") or clean_tool_args.get("from_chat")
                parsed_chat, parsed_mid = parse_telegram_post_link(src_raw, clean_tool_args.get("message_id"))
                if parsed_chat is None or parsed_mid is None:
                    return {
                        "ok": False,
                        "error": "INVALID_POST_LINK",
                        "message": "Provide a valid Telegram post link (e.g. https://t.me/Channel/17) or both from_chat and message_id.",
                    }
                clean_tool_args["from_chat"] = parsed_chat
                clean_tool_args["message_id"] = int(parsed_mid)
                if "hide_sender" not in clean_tool_args:
                    clean_tool_args["hide_sender"] = False
                targets = self._extract_targets(clean_tool_args)
                if not targets:
                    return {
                        "ok": False,
                        "error": "MISSING_TARGET",
                        "message": "Provide 'to_chat' or 'to_chats' / 'targets' destination chat(s).",
                    }
                # Pre-check permission for forwarding (check target type if client online, else require at least one send perm)
                perm_err = await self._precheck_target_permission(owner_user_id, cfg, targets[0])
                if perm_err is not None:
                    return perm_err
            else:
                req_perm = DIRECT_TOOL_REQUIRED_PERM.get(clean_tool_name)
                if req_perm and not cfg.get(req_perm):
                    return self.agent_engine._deny(req_perm)
                if clean_tool_name == "send_media_message":
                    targets = self._extract_targets(clean_tool_args)
                    if targets:
                        perm_err = await self._precheck_target_permission(owner_user_id, cfg, targets[0])
                        if perm_err is not None:
                            return perm_err
        else:
            clean_ai_instruction = str(ai_instruction or "").strip()[:1500]
            if not clean_ai_instruction:
                return {
                    "ok": False,
                    "error": "MISSING_AI_INSTRUCTION",
                    "message": "ai_instruction is required when execution_mode='ai_task'.",
                }

        # Validate schedule parameters & minimum intervals
        now = datetime.now(timezone.utc)
        tz_clean = str(tz_name or self.default_tz).strip() or self.default_tz
        # Verify timezone is valid
        _safe_zoneinfo(tz_clean)

        final_interval: int | None = None
        final_daily: str | None = None
        final_run_at: datetime | None = None

        if stype == "interval":
            min_iv = (
                max(1, int(settings.get("MIN_DIRECT_JOB_INTERVAL_MIN", 5)))
                if mode == "direct_tool"
                else max(5, int(settings.get("MIN_AI_JOB_INTERVAL_MIN", 15)))
            )
            if interval_minutes is None:
                return {"ok": False, "error": "MISSING_INTERVAL", "message": "interval_minutes is required for schedule_type='interval'."}
            iv = int(interval_minutes)
            if iv < min_iv and not ent.get("is_admin"):
                return {
                    "ok": False,
                    "error": "INTERVAL_TOO_SHORT",
                    "message": f"Minimum safe interval for {mode} jobs is {min_iv} minute(s).",
                }
            final_interval = max(1, iv)
        elif stype == "once":
            if run_at_iso:
                dt = parse_iso_utc(run_at_iso)
                if dt is None:
                    return {"ok": False, "error": "INVALID_RUN_AT", "message": "Invalid ISO-8601 run_at_iso timestamp."}
                final_run_at = dt
            elif delay_minutes is not None:
                final_run_at = now + timedelta(minutes=max(1, int(delay_minutes)))
            elif initial_delay_minutes is not None:
                final_run_at = now + timedelta(minutes=max(1, int(initial_delay_minutes)))
            else:
                return {"ok": False, "error": "MISSING_RUN_TIME", "message": "Provide delay_minutes or run_at_iso for schedule_type='once'."}
            if final_run_at <= now:
                final_run_at = now + timedelta(seconds=5)
        elif stype == "daily":
            try:
                hh, mm = _parse_daily_hhmm(daily_time)
            except ValueError as exc:
                return {"ok": False, "error": "INVALID_DAILY_TIME", "message": str(exc)}
            final_daily = f"{hh:02d}:{mm:02d}"

        if notify_owner is None:
            final_notify = True if (mode == "ai_task" or stype == "once") else False
        else:
            final_notify = bool(notify_owner)

        final_max_runs = int(max_runs) if max_runs is not None and int(max_runs) > 0 else None
        job_id = self._new_job_id()
        clean_title = str(title or "").strip()[:120] or f"{mode} job ({job_id})"

        row_payload = {
            "id": job_id,
            "owner_user_id": int(owner_user_id),
            "title": clean_title,
            "execution_mode": mode,
            "tool_name": clean_tool_name,
            "tool_args": clean_tool_args,
            "ai_instruction": clean_ai_instruction,
            "schedule_type": stype,
            "interval_minutes": final_interval,
            "daily_time": final_daily,
            "timezone": tz_clean,
            "run_at": final_run_at.isoformat() if final_run_at else None,
            "next_run_at": None,
            "last_run_at": None,
            "last_status": None,
            "last_error": None,
            "run_count": 0,
            "max_runs": final_max_runs,
            "notify_owner": final_notify,
            "status": "active",
        }

        created = await self.db.create_agent_job(row_payload)
        next_iso = self._register_aps_job(
            created,
            start_immediately=bool(start_immediately),
            initial_delay_minutes=initial_delay_minutes,
        )
        if next_iso:
            await self.db.update_agent_job(job_id, {"next_run_at": next_iso}, owner_user_id=owner_user_id)
            created["next_run_at"] = next_iso

        await self._invalidate_cache(owner_user_id)

        sched_lbl = format_job_schedule_label(created)
        next_human = ""
        if next_iso:
            nd = parse_iso_utc(next_iso)
            if nd:
                next_human = nd.astimezone(_safe_zoneinfo(tz_clean)).strftime("%Y-%m-%d %H:%M %Z")

        return {
            "ok": True,
            "job_id": job_id,
            "title": clean_title,
            "execution_mode": mode,
            "schedule": sched_lbl,
            "next_run_at": next_iso,
            "next_run_local": next_human,
            "start_immediately": bool(start_immediately),
            "summary": f"Scheduled {job_id} ({clean_title}) — {sched_lbl}. Next run: {next_human or next_iso or 'soon'}.",
            "message": f"Created scheduled job {job_id}: {clean_title} ({sched_lbl}). Next run: {next_human or 'scheduled'}.",
        }

    async def manage_job(
        self, owner_user_id: int, job_id: str, action: str
    ) -> dict[str, Any]:
        jid = str(job_id or "").strip().upper()
        act = str(action or "").strip().lower()
        if act not in ("pause", "resume", "delete", "run_now"):
            return {"ok": False, "error": "INVALID_ACTION", "message": "action must be pause, resume, delete, or run_now."}

        job = await self.db.get_agent_job(jid, owner_user_id=owner_user_id)
        if job is None:
            return {"ok": False, "error": "JOB_NOT_FOUND", "message": f"Scheduled job {jid} not found."}

        if act == "pause":
            self._remove_aps_job(jid)
            await self.db.update_agent_job(
                jid,
                {"status": "paused", "next_run_at": None},
                owner_user_id=owner_user_id,
            )
            await self._invalidate_cache(owner_user_id)
            return {"ok": True, "job_id": jid, "status": "paused", "message": f"Paused job {jid} ({job['title']})."}

        if act == "resume":
            if not await is_user_plan_active(self.db, self.cache, owner_user_id, feature="agent_task"):
                return {"ok": False, "error": "PLAN_REQUIRED", "message": "Your plan is expired. Renew to resume scheduled jobs."}
            max_jobs, _, _ = await self._get_user_max_jobs(owner_user_id)
            active_now = await self.db.list_agent_jobs(owner_user_id, status="active")
            if job.get("status") != "active" and len(active_now) >= max_jobs:
                return {"ok": False, "error": "JOB_QUOTA_REACHED", "message": f"Active job limit ({max_jobs}) reached."}
            job_copy = {**job, "status": "active", "next_run_at": None}
            next_iso = self._register_aps_job(job_copy, start_immediately=False)
            await self.db.update_agent_job(
                jid,
                {"status": "active", "next_run_at": next_iso, "last_error": None},
                owner_user_id=owner_user_id,
            )
            await self._invalidate_cache(owner_user_id)
            return {"ok": True, "job_id": jid, "status": "active", "next_run_at": next_iso, "message": f"Resumed job {jid} ({job['title']})."}

        if act == "delete":
            self._remove_aps_job(jid)
            await self.db.delete_agent_job(jid, owner_user_id=owner_user_id)
            await self._invalidate_cache(owner_user_id)
            return {"ok": True, "job_id": jid, "status": "deleted", "message": f"Deleted job {jid} ({job['title']})."}

        # act == "run_now"
        if not await is_user_plan_active(self.db, self.cache, owner_user_id, feature="agent_task"):
            return {"ok": False, "error": "PLAN_REQUIRED", "message": "Your plan is expired. Renew to run scheduled jobs."}
        asyncio.create_task(self._execute_job_tick(jid, force_run=True), name=f"agent_job_run_{jid}")
        return {"ok": True, "job_id": jid, "status": job.get("status"), "message": f"Triggered immediate run for job {jid} ({job['title']})."}

    async def pause_user_jobs(
        self, owner_user_id: int, *, reason: str = "paused_session", last_error: str | None = None
    ) -> int:
        """Pause all active agent_jobs for a user and remove them from APScheduler (logout/revoke/ban)."""
        jobs = await self.db.list_agent_jobs(owner_user_id, status="active")
        for j in jobs:
            self._remove_aps_job(str(j["id"]))
        count = await self.db.pause_all_user_agent_jobs(
            owner_user_id,
            status="paused",
            last_status=reason,
            last_error=last_error,
        )
        await self._invalidate_cache(owner_user_id)
        if count:
            logger.info("Paused %d active agent_job(s) for owner=%s (reason=%s).", count, owner_user_id, reason)
        return count

    # ------------------------------------------------------------------
    # Target & Permission Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_targets(tool_args: dict[str, Any]) -> list[Any]:
        raw_list = tool_args.get("to_chats") or tool_args.get("targets")
        if isinstance(raw_list, list) and raw_list:
            return [t for t in raw_list if str(t or "").strip()]
        single = tool_args.get("to_chat") or tool_args.get("target") or tool_args.get("chat_id")
        if single is not None and str(single).strip():
            return [single]
        return []

    async def _precheck_target_permission(
        self, owner_user_id: int, cfg: dict[str, Any], raw_target: Any
    ) -> dict[str, Any] | None:
        from agent_engine import _parse_chat_target

        try:
            _, client = await self.agent_engine._get_owner_client(owner_user_id)
            dest = await client.get_chat(_parse_chat_target(raw_target))
            if dest.type in (ChatType.PRIVATE, ChatType.BOT) and not cfg.get("perm_send_private"):
                return self.agent_engine._deny("perm_send_private")
            if dest.type in (ChatType.GROUP, ChatType.SUPERGROUP) and not cfg.get("perm_post_groups"):
                return self.agent_engine._deny("perm_post_groups")
            if dest.type == ChatType.CHANNEL and not cfg.get("perm_post_channels"):
                return self.agent_engine._deny("perm_post_channels")
            return None
        except Exception:
            # If client is temporarily offline or chat lookup fails, ensure at least one send perm is enabled
            if not any(cfg.get(k) for k in ("perm_post_groups", "perm_send_private", "perm_post_channels")):
                return self.agent_engine._deny("perm_post_groups")
            return None

    # ------------------------------------------------------------------
    # Execution Tick Engine (Strict Runtime Guards on EVERY Tick)
    # ------------------------------------------------------------------

    async def _execute_job_tick(self, job_id: str, *, force_run: bool = False) -> None:
        lock = self._job_locks.setdefault(job_id, asyncio.Lock())
        if lock.locked():
            logger.debug("Skipping overlapping tick for agent_job %s.", job_id)
            return

        async with lock:
            job = await self.db.get_agent_job(job_id)
            if job is None:
                self._remove_aps_job(job_id)
                return

            owner_id = int(job["owner_user_id"])
            if not force_run and job.get("status") != "active":
                self._remove_aps_job(job_id)
                return

            now = datetime.now(timezone.utc)

            # GUARD 1: Plan Expiry & Ban Check (Redis-cached)
            if not await is_user_plan_active(self.db, self.cache, owner_id, feature="agent_task"):
                self._remove_aps_job(job_id)
                await self.db.update_agent_job(
                    job_id,
                    {
                        "status": "paused",
                        "last_status": "paused_expired",
                        "last_error": "Plan expired or account suspended",
                        "last_run_at": now.isoformat(),
                        "next_run_at": None,
                    },
                    owner_user_id=owner_id,
                )
                await self._invalidate_cache(owner_id)
                logger.info("Paused agent_job %s for owner=%s due to expired plan/ban.", job_id, owner_id)
                return

            # GUARD 2: Fresh Owner Agent Config & Permissions
            cfg = await self.agent_engine.get_config(owner_id, force_fresh=True)
            mode = str(job.get("execution_mode") or "direct_tool").lower()
            tool_name = str(job.get("tool_name") or "").strip()
            tool_args = dict(job.get("tool_args") or {})

            # GUARD 3: Active Kurigram Session Check
            uid: int | None = None
            client: Any = None
            try:
                uid, client = await self.agent_engine._get_owner_client(owner_id)
            except Exception as exc:
                await self.db.update_agent_job(
                    job_id,
                    {
                        "last_run_at": now.isoformat(),
                        "last_status": "error",
                        "last_error": str(exc)[:300],
                        "next_run_at": self._get_aps_next_run_iso(job_id),
                    },
                    owner_user_id=owner_id,
                )
                await self._invalidate_cache(owner_id)
                return

            # Execute Tick
            summary_text = ""
            try:
                if mode == "direct_tool":
                    summary_text = await self._run_direct_tool(
                        owner_id=owner_id,
                        client=client,
                        cfg=cfg,
                        tool_name=tool_name,
                        tool_args=tool_args,
                    )
                else:
                    ai_prompt = str(job.get("ai_instruction") or "").strip()
                    res = await self.agent_engine.run_agent_chat(
                        owner_id,
                        ai_prompt,
                        trigger_source="scheduled_ai_job",
                        chat_key=f"job_{job_id}",
                    )
                    if not res.get("ok"):
                        raise RuntimeError(res.get("reply") or res.get("error") or "AI routine failed")
                    summary_text = str(res.get("reply") or "Completed.")[:400]

            except _PermissionDeniedTick as perm_exc:
                await self.db.update_agent_job(
                    job_id,
                    {
                        "last_run_at": now.isoformat(),
                        "last_status": "permission_denied",
                        "last_error": str(perm_exc)[:300],
                        "next_run_at": self._get_aps_next_run_iso(job_id),
                    },
                    owner_user_id=owner_id,
                )
                await self._invalidate_cache(owner_id)
                return

            except DEAD_SESSION_ERRORS as dead_exc:
                logger.warning("Dead session during agent_job %s (owner=%s): %s", job_id, owner_id, dead_exc)
                if uid is not None:
                    await self.manager.handle_session_revoked(
                        uid,
                        f"Scheduled job hit revoked session: {type(dead_exc).__name__}",
                        owner_user_id=owner_id,
                    )
                else:
                    await self.pause_user_jobs(owner_id, reason="paused_session", last_error=str(dead_exc))
                return

            except (FloodWait, FloodPremiumWait) as fw_exc:
                wait_s = _flood_wait_seconds(fw_exc)
                logger.warning("FloodWait (%ds) on agent_job %s (owner=%s).", wait_s, job_id, owner_id)
                await self.db.update_agent_job(
                    job_id,
                    {
                        "last_run_at": now.isoformat(),
                        "last_status": "skipped_floodwait",
                        "last_error": f"Telegram FloodWait {wait_s}s — skipped tick safely",
                        "next_run_at": self._get_aps_next_run_iso(job_id),
                    },
                    owner_user_id=owner_id,
                )
                await self._invalidate_cache(owner_id)
                return

            except (RPCError, Exception) as exc:
                logger.warning("Error executing agent_job %s (owner=%s): %s", job_id, owner_id, exc)
                await self.db.update_agent_job(
                    job_id,
                    {
                        "last_run_at": now.isoformat(),
                        "last_status": "error",
                        "last_error": str(exc)[:300],
                        "next_run_at": self._get_aps_next_run_iso(job_id),
                    },
                    owner_user_id=owner_id,
                )
                await self._invalidate_cache(owner_id)
                return

            # Success! Update run_count & check auto-completion
            new_count = int(job.get("run_count") or 0) + 1
            max_runs = job.get("max_runs")
            stype = str(job.get("schedule_type") or "interval").lower()
            is_completed = (stype == "once") or (max_runs is not None and new_count >= int(max_runs))

            updates: dict[str, Any] = {
                "run_count": new_count,
                "last_run_at": now.isoformat(),
                "last_status": "ok",
                "last_error": None,
            }
            if is_completed:
                self._remove_aps_job(job_id)
                updates["status"] = "completed"
                updates["next_run_at"] = None
            else:
                updates["next_run_at"] = self._get_aps_next_run_iso(job_id)

            await self.db.update_agent_job(job_id, updates, owner_user_id=owner_id)
            await self._invalidate_cache(owner_id)

            # Optional completion notification to owner via ftmgram bot
            if bool(job.get("notify_owner")):
                await self._notify_owner_completion(owner_id, job, new_count, summary_text, is_completed)

    async def _run_direct_tool(
        self,
        *,
        owner_id: int,
        client: Any,
        cfg: dict[str, Any],
        tool_name: str,
        tool_args: dict[str, Any],
    ) -> str:
        from agent_engine import _parse_chat_target, parse_telegram_post_link

        # Special multi-target + native forward integrity handler for copy_or_forward_message
        if tool_name == "copy_or_forward_message":
            src_raw = tool_args.get("post_link") or tool_args.get("from_chat")
            from_chat, msg_id = parse_telegram_post_link(src_raw, tool_args.get("message_id"))
            if from_chat is None or msg_id is None:
                raise ValueError("Invalid source chat or message_id in job arguments.")
            hide_sender = bool(tool_args.get("hide_sender", False))
            targets = self._extract_targets(tool_args)
            if not targets:
                raise ValueError("No destination chat specified.")

            sent_count = 0
            for idx, raw_t in enumerate(targets):
                dest = await client.get_chat(_parse_chat_target(raw_t))
                if dest.type in (ChatType.PRIVATE, ChatType.BOT) and not cfg.get("perm_send_private"):
                    raise _PermissionDeniedTick("Permission 'perm_send_private' is disabled.")
                if dest.type in (ChatType.GROUP, ChatType.SUPERGROUP) and not cfg.get("perm_post_groups"):
                    raise _PermissionDeniedTick("Permission 'perm_post_groups' is disabled.")
                if dest.type == ChatType.CHANNEL and not cfg.get("perm_post_channels"):
                    raise _PermissionDeniedTick("Permission 'perm_post_channels' is disabled.")

                if hide_sender:
                    await client.copy_message(chat_id=dest.id, from_chat_id=from_chat, message_id=int(msg_id))
                else:
                    await client.forward_messages(chat_id=dest.id, from_chat_id=from_chat, message_ids=int(msg_id))
                sent_count += 1
                if idx + 1 < len(targets):
                    await asyncio.sleep(random.uniform(15.0, 25.0))

            verb = "Copied" if hide_sender else "Forwarded"
            return f"{verb} post #{msg_id} from {from_chat} to {sent_count} target(s)."

        # Multi-target stagger support for send_group_message / send_private_message / post_channel_message / send_media_message
        raw_targets = tool_args.get("targets") or tool_args.get("to_chats")
        if isinstance(raw_targets, list) and len(raw_targets) > 1 and tool_name in (
            "send_group_message",
            "send_private_message",
            "post_channel_message",
            "send_media_message",
        ):
            target_key = "chat_id" if tool_name in ("send_group_message", "post_channel_message") else "target"
            sent_count = 0
            for idx, raw_t in enumerate(raw_targets):
                single_args = {**tool_args, target_key: raw_t}
                res = await self.agent_engine._dispatch_tool(
                    owner_user_id=owner_id,
                    cfg=cfg,
                    trigger_source="scheduled_job",
                    tool_name=tool_name,
                    args=single_args,
                )
                if not res.get("ok"):
                    if res.get("error") == "PERMISSION_DENIED":
                        raise _PermissionDeniedTick(res.get("message") or "Permission denied.")
                    raise RuntimeError(res.get("message") or res.get("error") or f"{tool_name} failed")
                sent_count += 1
                if idx + 1 < len(raw_targets):
                    await asyncio.sleep(random.uniform(15.0, 25.0))
            return f"Executed {tool_name} across {sent_count} target(s)."

        # Standard single direct tool execution (ZERO LLM cost)
        res = await self.agent_engine._dispatch_tool(
            owner_user_id=owner_id,
            cfg=cfg,
            trigger_source="scheduled_job",
            tool_name=tool_name,
            args=tool_args,
        )
        if not res.get("ok"):
            if res.get("error") == "PERMISSION_DENIED":
                raise _PermissionDeniedTick(res.get("message") or "Permission denied.")
            raise RuntimeError(res.get("message") or res.get("error") or f"{tool_name} failed")
        return str(res.get("message") or f"Executed {tool_name} successfully.")

    async def _notify_owner_completion(
        self,
        owner_id: int,
        job: dict[str, Any],
        run_count: int,
        summary_text: str,
        is_completed: bool,
    ) -> None:
        bot = getattr(self.agent_engine, "bot", None)
        if bot is None or not getattr(bot, "is_running", False):
            return
        try:
            from emojis import RichText

            r = RichText()
            status_tag = "Completed" if is_completed else f"Run #{run_count}"
            r.line(f"Scheduled Job {status_tag} — {job['id']}", icon="ai_task_done")
            r.line(f"Task: {job.get('title') or job['id']}", icon="ai_agent")
            if summary_text:
                r.line(summary_text[:350])
            await bot.send_ui(owner_id, r)
        except Exception as exc:
            logger.debug("Job completion notice failed for owner=%s job=%s: %s", owner_id, job.get("id"), exc)


class _PermissionDeniedTick(Exception):
    """Internal sentinel raised when owner revoked a required permission before a scheduled tick."""
