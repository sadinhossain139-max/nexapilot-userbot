from __future__ import annotations

import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Awaitable, Callable, Iterable

from config import ADMIN_USER_IDS
from escrow_service import EscrowPermissionError, EscrowValidationError, normalize_bd_wallet

logger = logging.getLogger("nexapilot.group_moderation")

DEFAULT_WARNING_EXPIRY_DAYS = 30
FLOOD_WINDOW_SECONDS = 8.0
FLOOD_MAX_MESSAGES = 5
DUPLICATE_SPAM_WINDOW_SECONDS = 20.0
DUPLICATE_SPAM_THRESHOLD = 3


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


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


def _norm_ident(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").strip().lower().lstrip("@"))


class GroupModerationService:
    """
    Phase 1 Group Management Service:
    - Escalating warning system (1: warn, 2: 1h mute, 3: 24h mute, 4+: 7d mute + Owner ban proposal) + appeals
    - Timed mutes with auto-unmute
    - Bans (separate from mute, reason + evidence, Owner-only unban)
    - Scammer registry (Telegram ID, username history, wallet numbers, pattern, evidence)
    - Spam/flood auto-detect + Fake admin impersonation detector
    - Full audit logging
    """

    def __init__(self, store: Any, *, owner_ids: Iterable[int] | None = None) -> None:
        self.store = store
        self._owner_ids: set[int] = set(int(x) for x in (owner_ids if owner_ids is not None else ADMIN_USER_IDS))
        # In-memory sliding windows for fast flood/spam detection: (group_id, user_id) -> deque[(ts, text_norm)]
        self._msg_windows: dict[tuple[int, int], deque[tuple[float, str]]] = {}

    def is_owner(self, user_id: int) -> bool:
        return int(user_id) in self._owner_ids

    def _require_owner(self, actor_id: int, action_label: str) -> None:
        if not self.is_owner(actor_id):
            raise EscrowPermissionError(
                f"Owner-only moderation action denied: '{action_label}' requires Owner privileges."
            )

    async def _require_admin_or_owner(self, actor_id: int, action_label: str) -> str:
        if self.is_owner(actor_id):
            return "owner"
        adm = await self.store.get_escrow_admin(actor_id)
        if adm and adm.get("is_active", True):
            return "admin"
        raise EscrowPermissionError(f"Admin or Owner permission required for '{action_label}'.")

    async def _audit(
        self,
        *,
        actor_user_id: int,
        actor_role: str,
        action: str,
        entity_type: str,
        entity_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        try:
            await self.store.create_audit_log(
                {
                    "actor_user_id": int(actor_user_id),
                    "actor_role": actor_role,
                    "action": action,
                    "entity_type": entity_type,
                    "entity_id": str(entity_id) if entity_id is not None else None,
                    "details": details or {},
                }
            )
        except Exception as exc:
            logger.warning("Failed to record moderation audit log (%s): %s", action, exc)

    # -----------------------------------------------------------------------
    # 1. Escalating Warning System + Appeals
    # -----------------------------------------------------------------------

    async def get_active_warnings(
        self, group_chat_id: int, target_user_id: int, *, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        ref_now = now or _now_utc()
        rows = await self.store.list_warnings(group_chat_id, target_user_id, only_active=True)
        valid: list[dict[str, Any]] = []
        for w in rows:
            exp = _parse_iso(w.get("expires_at"))
            if exp is not None and exp <= ref_now:
                await self.store.update_warning(int(w["id"]), {"is_active": False})
                continue
            valid.append(w)
        return valid

    async def issue_warning(
        self,
        *,
        group_chat_id: int,
        target_user_id: int,
        reason: str,
        issued_by: int,
        target_username: str | None = None,
        expiry_days: int = DEFAULT_WARNING_EXPIRY_DAYS,
        is_system: bool = False,
    ) -> dict[str, Any]:
        """
        Issue a warning with automatic escalating punishment:
          1st -> warn (সতর্কবার্তা)
          2nd -> mute_1h (1 hour mute)
          3rd -> mute_24h (24 hour mute)
          4th+ -> mute_7d_ban_proposed (7 day mute + ban proposal sent to Owner)
        """
        role = "system" if is_system else await self._require_admin_or_owner(issued_by, "issue_warning")
        clean_reason = str(reason or "").strip()[:300]
        if not clean_reason:
            raise EscrowValidationError("Warning reason is required.")

        active = await self.get_active_warnings(group_chat_id, target_user_id)
        warn_num = len(active) + 1
        expires_at = (_now_utc() + timedelta(days=max(1, int(expiry_days)))).isoformat()

        mute_minutes = 0
        ban_proposed = False
        if warn_num == 1:
            punishment = "warn"
        elif warn_num == 2:
            punishment = "mute_1h"
            mute_minutes = 60
        elif warn_num == 3:
            punishment = "mute_24h"
            mute_minutes = 24 * 60
        else:
            punishment = "mute_7d_ban_proposed"
            mute_minutes = 7 * 24 * 60
            ban_proposed = True

        warning_row = await self.store.create_warning(
            {
                "group_chat_id": int(group_chat_id),
                "target_user_id": int(target_user_id),
                "target_username": (target_username or "").lstrip("@") or None,
                "reason": clean_reason,
                "issued_by": int(issued_by),
                "warning_number": warn_num,
                "punishment_applied": punishment,
                "expires_at": expires_at,
                "is_active": True,
                "appeal_status": "none",
            }
        )

        mute_row: dict[str, Any] | None = None
        if mute_minutes > 0:
            mute_row = await self.mute_user(
                group_chat_id=group_chat_id,
                target_user_id=target_user_id,
                duration_minutes=mute_minutes,
                reason=f"Auto-punishment (Warning #{warn_num}): {clean_reason}",
                muted_by=issued_by,
                is_system=True,
            )

        await self._audit(
            actor_user_id=issued_by,
            actor_role=role,
            action="issue_warning",
            entity_type="warning",
            entity_id=str(warning_row.get("id")),
            details={
                "group_chat_id": int(group_chat_id),
                "target_user_id": int(target_user_id),
                "warning_number": warn_num,
                "punishment": punishment,
                "ban_proposed": ban_proposed,
            },
        )
        return {
            "ok": True,
            "warning": warning_row,
            "warning_number": warn_num,
            "punishment": punishment,
            "mute": mute_row,
            "ban_proposed_to_owner": ban_proposed,
        }

    async def submit_warning_appeal(
        self, *, warning_id: int, user_id: int, appeal_text: str
    ) -> dict[str, Any]:
        w = await self.store.get_warning(warning_id)
        if not w:
            raise EscrowValidationError("Warning not found.")
        if int(w["target_user_id"]) != int(user_id):
            raise EscrowPermissionError("You can only appeal your own warning.")
        if not w.get("is_active", True):
            raise EscrowValidationError("This warning is already inactive.")
        txt = str(appeal_text or "").strip()[:500]
        if not txt:
            raise EscrowValidationError("Provide a reason for your appeal.")
        updated = await self.store.update_warning(
            warning_id, {"appeal_status": "pending", "appeal_text": txt}
        )
        await self._audit(
            actor_user_id=user_id,
            actor_role="user",
            action="submit_warning_appeal",
            entity_type="warning",
            entity_id=str(warning_id),
            details={"appeal_text": txt[:200]},
        )
        return {"ok": True, "warning": updated}

    async def resolve_warning_appeal(
        self, *, warning_id: int, resolver_id: int, approve: bool
    ) -> dict[str, Any]:
        role = await self._require_admin_or_owner(resolver_id, "resolve_warning_appeal")
        w = await self.store.get_warning(warning_id)
        if not w:
            raise EscrowValidationError("Warning not found.")
        updates: dict[str, Any] = {
            "appeal_status": "approved" if approve else "rejected",
            "appeal_resolved_by": int(resolver_id),
        }
        if approve:
            updates["is_active"] = False
        updated = await self.store.update_warning(warning_id, updates)
        await self._audit(
            actor_user_id=resolver_id,
            actor_role=role,
            action="approve_warning_appeal" if approve else "reject_warning_appeal",
            entity_type="warning",
            entity_id=str(warning_id),
        )
        return {"ok": True, "warning": updated}

    # -----------------------------------------------------------------------
    # 2. Timed Mute & Auto-Unmute
    # -----------------------------------------------------------------------

    async def mute_user(
        self,
        *,
        group_chat_id: int,
        target_user_id: int,
        duration_minutes: int,
        reason: str,
        muted_by: int,
        is_system: bool = False,
    ) -> dict[str, Any]:
        role = "system" if is_system else await self._require_admin_or_owner(muted_by, "mute_user")
        mins = max(1, int(duration_minutes))
        unmute_at = (_now_utc() + timedelta(minutes=mins)).isoformat()
        row = await self.store.create_mute(
            {
                "group_chat_id": int(group_chat_id),
                "target_user_id": int(target_user_id),
                "reason": str(reason or "Muted").strip()[:300],
                "muted_by": int(muted_by),
                "unmute_at": unmute_at,
                "is_active": True,
            }
        )
        await self._audit(
            actor_user_id=muted_by,
            actor_role=role,
            action="mute_user",
            entity_type="mute",
            entity_id=str(row.get("id")),
            details={"group_chat_id": int(group_chat_id), "target_user_id": int(target_user_id), "duration_minutes": mins},
        )
        return row

    async def process_expired_mutes(
        self,
        *,
        now: datetime | None = None,
        unmute_callback: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> list[dict[str, Any]]:
        """Auto-unmute any active mute whose unmute_at timestamp has passed."""
        ref_now = now or _now_utc()
        active_mutes = await self.store.list_active_mutes()
        unmuted: list[dict[str, Any]] = []
        for m in active_mutes:
            exp = _parse_iso(m.get("unmute_at"))
            if exp is not None and exp <= ref_now:
                if unmute_callback is not None:
                    try:
                        await unmute_callback(int(m["group_chat_id"]), int(m["target_user_id"]))
                    except Exception as exc:
                        logger.warning("Telegram auto-unmute callback failed: %s", exc)
                upd = await self.store.update_mute(
                    int(m["id"]),
                    {"is_active": False, "unmuted_at": ref_now.isoformat()},
                )
                await self._audit(
                    actor_user_id=0,
                    actor_role="system",
                    action="auto_unmute",
                    entity_type="mute",
                    entity_id=str(m["id"]),
                    details={"group_chat_id": int(m["group_chat_id"]), "target_user_id": int(m["target_user_id"])},
                )
                unmuted.append(upd or m)
        return unmuted

    # -----------------------------------------------------------------------
    # 3. Ban System (Separate from Mute; Evidence + Reason; Owner-Only Unban)
    # -----------------------------------------------------------------------

    async def ban_user(
        self,
        *,
        group_chat_id: int,
        target_user_id: int,
        reason: str,
        evidence: str,
        banned_by: int,
        target_username: str | None = None,
    ) -> dict[str, Any]:
        role = await self._require_admin_or_owner(banned_by, "ban_user")
        clean_reason = str(reason or "").strip()[:300]
        if not clean_reason:
            raise EscrowValidationError("Ban reason is required.")
        row = await self.store.create_ban(
            {
                "group_chat_id": int(group_chat_id),
                "target_user_id": int(target_user_id),
                "target_username": (target_username or "").lstrip("@") or None,
                "reason": clean_reason,
                "evidence": str(evidence or "").strip()[:600] or None,
                "banned_by": int(banned_by),
                "is_active": True,
            }
        )
        await self._audit(
            actor_user_id=banned_by,
            actor_role=role,
            action="ban_user",
            entity_type="ban",
            entity_id=str(row.get("id")),
            details={"group_chat_id": int(group_chat_id), "target_user_id": int(target_user_id), "reason": clean_reason},
        )
        return row

    async def unban_user(
        self, *, group_chat_id: int, target_user_id: int, owner_id: int
    ) -> dict[str, Any]:
        """OWNER-ONLY: Only the Owner can unban a banned user."""
        self._require_owner(owner_id, "unban_user")
        bans = await self.store.list_bans(group_chat_id=group_chat_id, only_active=True)
        matches = [b for b in bans if int(b["target_user_id"]) == int(target_user_id)]
        if not matches:
            raise EscrowValidationError("No active ban record found for this user in this group.")
        now_iso = _now_utc().isoformat()
        updated = None
        for b in matches:
            updated = await self.store.update_ban(
                int(b["id"]),
                {"is_active": False, "unbanned_by": int(owner_id), "unbanned_at": now_iso},
            )
        await self._audit(
            actor_user_id=owner_id,
            actor_role="owner",
            action="unban_user",
            entity_type="ban",
            entity_id=str(target_user_id),
            details={"group_chat_id": int(group_chat_id)},
        )
        return {"ok": True, "ban": updated}

    # -----------------------------------------------------------------------
    # 4. Scammer Registry (ID, Username History, Wallets, Pattern, Evidence)
    # -----------------------------------------------------------------------

    async def add_scammer(
        self,
        *,
        actor_id: int,
        telegram_user_id: int | None = None,
        usernames: Iterable[str] = (),
        wallet_numbers: Iterable[str] = (),
        scam_pattern: str = "",
        evidence: str = "",
    ) -> dict[str, Any]:
        role = await self._require_admin_or_owner(actor_id, "add_scammer")
        clean_unames = sorted({str(u).strip().lstrip("@").lower() for u in usernames if str(u or "").strip()})
        clean_wallets: list[str] = []
        for w in wallet_numbers:
            if str(w or "").strip():
                norm = normalize_bd_wallet(str(w))
                if norm and norm not in clean_wallets:
                    clean_wallets.append(norm)
        if telegram_user_id is None and not clean_unames and not clean_wallets:
            raise EscrowValidationError("Provide at least one identifier: telegram_user_id, username, or wallet number.")

        row = await self.store.create_scammer(
            {
                "telegram_user_id": int(telegram_user_id) if telegram_user_id is not None else None,
                "username_history": clean_unames,
                "wallet_numbers": clean_wallets,
                "scam_pattern": str(scam_pattern or "").strip()[:300] or None,
                "evidence": str(evidence or "").strip()[:800] or None,
                "added_by": int(actor_id),
                "is_active": True,
            }
        )
        await self._audit(
            actor_user_id=actor_id,
            actor_role=role,
            action="add_scammer",
            entity_type="scammer",
            entity_id=str(row.get("id")),
            details={"telegram_user_id": telegram_user_id, "usernames": clean_unames, "wallets": clean_wallets},
        )
        return row

    async def remove_scammer(self, *, scammer_id: int, owner_id: int) -> dict[str, Any]:
        """OWNER-ONLY: Deactivate a scammer registry entry."""
        self._require_owner(owner_id, "remove_scammer")
        updated = await self.store.update_scammer(scammer_id, {"is_active": False})
        if not updated:
            raise EscrowValidationError("Scammer entry not found.")
        await self._audit(
            actor_user_id=owner_id,
            actor_role="owner",
            action="remove_scammer",
            entity_type="scammer",
            entity_id=str(scammer_id),
        )
        return {"ok": True, "scammer": updated}

    async def check_scammer(
        self,
        *,
        telegram_user_id: int | None = None,
        username: str | None = None,
        wallet_number: str | None = None,
    ) -> list[dict[str, Any]]:
        """Match a user/wallet against active scammer records (ID, username history, or wallet number)."""
        rows = await self.store.list_scammers(only_active=True)
        want_uid = int(telegram_user_id) if telegram_user_id is not None else None
        want_uname = str(username or "").strip().lstrip("@").lower()
        want_wallet: str | None = None
        if wallet_number and str(wallet_number).strip():
            try:
                want_wallet = normalize_bd_wallet(wallet_number)
            except EscrowValidationError:
                want_wallet = re.sub(r"\D+", "", str(wallet_number))

        hits: list[dict[str, Any]] = []
        for s in rows:
            reasons: list[str] = []
            if want_uid is not None and s.get("telegram_user_id") is not None and int(s["telegram_user_id"]) == want_uid:
                reasons.append("telegram_user_id")
            if want_uname and want_uname in [str(u).lower().lstrip("@") for u in (s.get("username_history") or [])]:
                reasons.append("username_history")
            if want_wallet and want_wallet in [str(w) for w in (s.get("wallet_numbers") or [])]:
                reasons.append("wallet_number")
            if reasons:
                hits.append({**s, "matched_on": reasons})
        return hits

    # -----------------------------------------------------------------------
    # 5. Flood / Spam Auto-Detector & Fake Admin Impersonation Detector
    # -----------------------------------------------------------------------

    def check_flood_spam(
        self,
        *,
        group_chat_id: int,
        user_id: int,
        message_text: str,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Detect rapid message flooding or repeated duplicate spam."""
        ts = now_ts if now_ts is not None else time.monotonic()
        key = (int(group_chat_id), int(user_id))
        win = self._msg_windows.setdefault(key, deque(maxlen=20))
        norm_text = re.sub(r"\s+", " ", str(message_text or "").strip().lower())
        win.append((ts, norm_text))

        # Prune messages older than DUPLICATE_SPAM_WINDOW_SECONDS
        while win and (ts - win[0][0]) > DUPLICATE_SPAM_WINDOW_SECONDS:
            win.popleft()

        recent_flood = sum(1 for t, _ in win if (ts - t) <= FLOOD_WINDOW_SECONDS)
        if recent_flood >= FLOOD_MAX_MESSAGES:
            return {
                "is_spam": True,
                "kind": "flood",
                "reason": f"Message flooding ({recent_flood} messages in {int(FLOOD_WINDOW_SECONDS)}s)",
                "action": "delete_and_warn",
            }

        if norm_text:
            dup_count = sum(1 for _, txt in win if txt == norm_text)
            if dup_count >= DUPLICATE_SPAM_THRESHOLD:
                return {
                    "is_spam": True,
                    "kind": "duplicate_spam",
                    "reason": f"Repeated identical spam message ({dup_count}x)",
                    "action": "delete_and_warn",
                }
        return {"is_spam": False, "kind": None, "reason": None, "action": None}

    @staticmethod
    def check_fake_admin_impersonation(
        *,
        user_id: int,
        display_name: str | None,
        username: str | None,
        registered_admins: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Detect non-admin users mimicking a registered escrow admin's name or username."""
        uid = int(user_id)
        admin_ids = {int(a["telegram_user_id"]) for a in registered_admins if a.get("is_active", True)}
        if uid in admin_ids:
            return {"is_impersonator": False, "impersonated_admin": None, "reason": None}

        u_name = _norm_ident(display_name)
        u_handle = _norm_ident(username)

        for adm in registered_admins:
            if not adm.get("is_active", True):
                continue
            a_name = _norm_ident(adm.get("display_name"))
            a_handle = _norm_ident(adm.get("username"))

            if u_name and a_name and len(a_name) >= 4:
                sim = SequenceMatcher(None, u_name, a_name).ratio()
                if u_name == a_name or sim >= 0.86:
                    return {
                        "is_impersonator": True,
                        "impersonated_admin": adm,
                        "reason": f"Display name '{display_name}' closely mimics escrow admin '{adm.get('display_name')}'",
                    }
            if u_handle and a_handle and len(a_handle) >= 4:
                sim = SequenceMatcher(None, u_handle, a_handle).ratio()
                if sim >= 0.85:
                    return {
                        "is_impersonator": True,
                        "impersonated_admin": adm,
                        "reason": f"Username '@{username}' closely mimics escrow admin '@{adm.get('username')}'",
                    }
        return {"is_impersonator": False, "impersonated_admin": None, "reason": None}
