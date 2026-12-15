from __future__ import annotations

import copy
import logging
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("nexapilot.escrow_store")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SupabaseEscrowStore:
    """
    Async persistence adapter for Phase 1 Escrow & Group Management tables
    using NexaPilot's existing SupabaseStore (_client + _run threadpool wrapper).
    """

    def __init__(self, supabase_store: Any) -> None:
        self._store = supabase_store

    @property
    def _client(self) -> Any:
        return self._store._client

    async def _run(self, fn: Any) -> Any:
        return await self._store._run(fn)

    # -- Escrow Admins --

    async def upsert_escrow_admin(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "updated_at": _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_admins")
            .upsert(p, on_conflict="telegram_user_id")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def get_escrow_admin(self, telegram_user_id: int) -> dict[str, Any] | None:
        uid = int(telegram_user_id)
        res = await self._run(
            lambda: self._client.table("escrow_admins")
            .select("*")
            .eq("telegram_user_id", uid)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def list_escrow_admins(self, *, only_active: bool = True) -> list[dict[str, Any]]:
        def _q() -> Any:
            q = self._client.table("escrow_admins").select("*")
            if only_active:
                q = q.eq("is_active", True)
            return q.order("telegram_user_id").execute()

        res = await self._run(_q)
        return list(res.data or [])

    async def update_escrow_admin(
        self, telegram_user_id: int, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        uid = int(telegram_user_id)
        payload = {**updates, "updated_at": _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_admins")
            .update(p)
            .eq("telegram_user_id", uid)
            .execute()
        )
        return res.data[0] if res.data else None

    # -- Escrow Deals --

    async def create_deal(self, row: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        payload = {**row, "created_at": row.get("created_at") or now, "updated_at": now}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_deals").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def get_deal(self, deal_id: str) -> dict[str, Any] | None:
        did = str(deal_id).strip().upper()
        res = await self._run(
            lambda: self._client.table("escrow_deals")
            .select("*")
            .eq("id", did)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def update_deal(self, deal_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        did = str(deal_id).strip().upper()
        payload = {**updates, "updated_at": _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_deals")
            .update(p)
            .eq("id", did)
            .execute()
        )
        return res.data[0] if res.data else None

    async def list_deals(
        self,
        *,
        status: str | None = None,
        admin_id: int | None = None,
        user_id: int | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        def _q() -> Any:
            q = self._client.table("escrow_deals").select("*")
            if status:
                q = q.eq("status", status)
            if admin_id is not None:
                q = q.eq("assigned_admin_id", int(admin_id))
            if user_id is not None:
                uid = int(user_id)
                q = q.or_(f"buyer_id.eq.{uid},seller_id.eq.{uid}")
            return q.order("created_at", desc=True).limit(limit).execute()

        res = await self._run(_q)
        return list(res.data or [])

    # -- TrxID Anti-Replay --

    async def is_trx_id_used(self, trx_id_norm: str) -> dict[str, Any] | None:
        res = await self._run(
            lambda: self._client.table("escrow_used_trx_ids")
            .select("*")
            .eq("trx_id_norm", trx_id_norm)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def record_trx_id(
        self, trx_id_norm: str, deal_id: str, kind: str, submitted_by: int
    ) -> dict[str, Any]:
        payload = {
            "trx_id_norm": trx_id_norm,
            "deal_id": deal_id,
            "kind": kind,
            "submitted_by": int(submitted_by),
            "created_at": _now_iso(),
        }
        res = await self._run(
            lambda p=payload: self._client.table("escrow_used_trx_ids").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    # -- Group Warnings --

    async def create_warning(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("group_warnings").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def get_warning(self, warning_id: int) -> dict[str, Any] | None:
        wid = int(warning_id)
        res = await self._run(
            lambda: self._client.table("group_warnings")
            .select("*")
            .eq("id", wid)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def list_warnings(
        self, group_chat_id: int, target_user_id: int | None = None, *, only_active: bool = True
    ) -> list[dict[str, Any]]:
        def _q() -> Any:
            q = (
                self._client.table("group_warnings")
                .select("*")
                .eq("group_chat_id", int(group_chat_id))
            )
            if target_user_id is not None:
                q = q.eq("target_user_id", int(target_user_id))
            if only_active:
                q = q.eq("is_active", True)
            return q.order("created_at", desc=True).execute()

        res = await self._run(_q)
        return list(res.data or [])

    async def update_warning(self, warning_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        wid = int(warning_id)
        res = await self._run(
            lambda: self._client.table("group_warnings")
            .update(updates)
            .eq("id", wid)
            .execute()
        )
        return res.data[0] if res.data else None

    # -- Group Mutes --

    async def create_mute(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("group_mutes").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def list_active_mutes(self, group_chat_id: int | None = None) -> list[dict[str, Any]]:
        def _q() -> Any:
            q = self._client.table("group_mutes").select("*").eq("is_active", True)
            if group_chat_id is not None:
                q = q.eq("group_chat_id", int(group_chat_id))
            return q.order("unmute_at", desc=False).execute()

        res = await self._run(_q)
        return list(res.data or [])

    async def update_mute(self, mute_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        mid = int(mute_id)
        res = await self._run(
            lambda: self._client.table("group_mutes")
            .update(updates)
            .eq("id", mid)
            .execute()
        )
        return res.data[0] if res.data else None

    # -- Group Bans --

    async def create_ban(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("group_bans").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def list_bans(
        self, group_chat_id: int | None = None, *, only_active: bool = True
    ) -> list[dict[str, Any]]:
        def _q() -> Any:
            q = self._client.table("group_bans").select("*")
            if group_chat_id is not None:
                q = q.eq("group_chat_id", int(group_chat_id))
            if only_active:
                q = q.eq("is_active", True)
            return q.order("created_at", desc=True).execute()

        res = await self._run(_q)
        return list(res.data or [])

    async def update_ban(self, ban_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        bid = int(ban_id)
        res = await self._run(
            lambda: self._client.table("group_bans")
            .update(updates)
            .eq("id", bid)
            .execute()
        )
        return res.data[0] if res.data else None

    # -- Scammer Registry --

    async def create_scammer(self, row: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        payload = {**row, "created_at": now, "updated_at": now}
        res = await self._run(
            lambda p=payload: self._client.table("scammer_registry").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def list_scammers(self, *, only_active: bool = True) -> list[dict[str, Any]]:
        def _q() -> Any:
            q = self._client.table("scammer_registry").select("*")
            if only_active:
                q = q.eq("is_active", True)
            return q.order("created_at", desc=True).execute()

        res = await self._run(_q)
        return list(res.data or [])

    async def update_scammer(
        self, scammer_id: int, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        sid = int(scammer_id)
        payload = {**updates, "updated_at": _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("scammer_registry")
            .update(p)
            .eq("id", sid)
            .execute()
        )
        return res.data[0] if res.data else None

    # -- Audit Logs --

    async def create_audit_log(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_audit_logs").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def list_audit_logs(self, *, limit: int = 50, entity_id: str | None = None) -> list[dict[str, Any]]:
        def _q() -> Any:
            q = self._client.table("escrow_audit_logs").select("*")
            if entity_id:
                q = q.eq("entity_id", str(entity_id))
            return q.order("created_at", desc=True).limit(limit).execute()

        res = await self._run(_q)
        return list(res.data or [])

    # -- Phase 2: Ratings --

    async def create_rating(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_ratings").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def list_ratings_for_user(self, target_user_id: int, *, limit: int = 50) -> list[dict[str, Any]]:
        uid = int(target_user_id)
        res = await self._run(
            lambda: self._client.table("escrow_ratings")
            .select("*")
            .eq("target_user_id", uid)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return list(res.data or [])

    async def list_ratings_for_deal(self, deal_id: str) -> list[dict[str, Any]]:
        did = str(deal_id).strip().upper()
        res = await self._run(
            lambda: self._client.table("escrow_ratings")
            .select("*")
            .eq("deal_id", did)
            .execute()
        )
        return list(res.data or [])

    # -- Phase 2: Dispute Votes --

    async def create_dispute_vote(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_dispute_votes")
            .upsert(p, on_conflict="deal_id,voter_id")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def list_dispute_votes(self, deal_id: str) -> list[dict[str, Any]]:
        did = str(deal_id).strip().upper()
        res = await self._run(
            lambda: self._client.table("escrow_dispute_votes")
            .select("*")
            .eq("deal_id", did)
            .order("created_at", desc=False)
            .execute()
        )
        return list(res.data or [])

    # -- Phase 2: SMS / Notification Payment Match Suggestions --

    async def create_payment_match(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_payment_matches").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def list_payment_matches(self, admin_id: int, *, limit: int = 30) -> list[dict[str, Any]]:
        aid = int(admin_id)
        res = await self._run(
            lambda: self._client.table("escrow_payment_matches")
            .select("*")
            .eq("admin_id", aid)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return list(res.data or [])

    # -- Phase 2: Group Settings (Rose-Replacement) --

    async def get_group_settings(self, group_chat_id: int) -> dict[str, Any] | None:
        gid = int(group_chat_id)
        res = await self._run(
            lambda: self._client.table("group_settings")
            .select("*")
            .eq("group_chat_id", gid)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def upsert_group_settings(self, group_chat_id: int, updates: dict[str, Any]) -> dict[str, Any]:
        payload = {"group_chat_id": int(group_chat_id), **updates, "updated_at": _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("group_settings")
            .upsert(p, on_conflict="group_chat_id")
            .execute()
        )
        return res.data[0] if res.data else payload

    # -- Phase 2: Group Notes --

    async def upsert_group_note(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "updated_at": _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("group_notes")
            .upsert(p, on_conflict="group_chat_id,note_name")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def get_group_note(self, group_chat_id: int, note_name: str) -> dict[str, Any] | None:
        gid = int(group_chat_id)
        nm = str(note_name).strip().lower()
        res = await self._run(
            lambda: self._client.table("group_notes")
            .select("*")
            .eq("group_chat_id", gid)
            .eq("note_name", nm)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def list_group_notes(self, group_chat_id: int) -> list[dict[str, Any]]:
        gid = int(group_chat_id)
        res = await self._run(
            lambda: self._client.table("group_notes")
            .select("*")
            .eq("group_chat_id", gid)
            .order("note_name")
            .execute()
        )
        return list(res.data or [])

    async def delete_group_note(self, group_chat_id: int, note_name: str) -> bool:
        gid = int(group_chat_id)
        nm = str(note_name).strip().lower()
        res = await self._run(
            lambda: self._client.table("group_notes")
            .delete()
            .eq("group_chat_id", gid)
            .eq("note_name", nm)
            .execute()
        )
        return bool(res.data)

    # -- Phase 2: Group Keyword Filters --

    async def upsert_group_filter(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "is_active": True, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("group_filters")
            .upsert(p, on_conflict="group_chat_id,keyword")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def list_group_filters(self, group_chat_id: int, *, only_active: bool = True) -> list[dict[str, Any]]:
        gid = int(group_chat_id)

        def _q() -> Any:
            q = self._client.table("group_filters").select("*").eq("group_chat_id", gid)
            if only_active:
                q = q.eq("is_active", True)
            return q.order("keyword").execute()

        res = await self._run(_q)
        return list(res.data or [])

    async def delete_group_filter(self, group_chat_id: int, keyword: str) -> bool:
        gid = int(group_chat_id)
        kw = str(keyword).strip().lower()
        res = await self._run(
            lambda: self._client.table("group_filters")
            .delete()
            .eq("group_chat_id", gid)
            .eq("keyword", kw)
            .execute()
        )
        return bool(res.data)

    # -- Phase 2: Captcha Challenges --

    async def create_captcha(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("group_captcha_challenges").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def get_pending_captcha(self, group_chat_id: int, user_id: int) -> dict[str, Any] | None:
        gid, uid = int(group_chat_id), int(user_id)
        res = await self._run(
            lambda: self._client.table("group_captcha_challenges")
            .select("*")
            .eq("group_chat_id", gid)
            .eq("user_id", uid)
            .eq("status", "pending")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def update_captcha(self, captcha_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        cid = int(captcha_id)
        res = await self._run(
            lambda: self._client.table("group_captcha_challenges")
            .update(updates)
            .eq("id", cid)
            .execute()
        )
        return res.data[0] if res.data else None

    # -- Phase 2: Federations --

    async def create_federation(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("group_federations").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def get_federation(self, federation_id: str) -> dict[str, Any] | None:
        fid = str(federation_id).strip()
        res = await self._run(
            lambda: self._client.table("group_federations")
            .select("*")
            .eq("id", fid)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def update_federation(self, federation_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        fid = str(federation_id).strip()
        res = await self._run(
            lambda: self._client.table("group_federations")
            .update(updates)
            .eq("id", fid)
            .execute()
        )
        return res.data[0] if res.data else None

    async def list_federations(self) -> list[dict[str, Any]]:
        res = await self._run(
            lambda: self._client.table("group_federations").select("*").execute()
        )
        return list(res.data or [])

    # -- AI-First: Pending Deal Proposals (Confirm-Before-Create) --

    async def create_pending_proposal(self, row: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        payload = {**row, "created_at": row.get("created_at") or now, "updated_at": now}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_pending_proposals").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def get_pending_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        pid = str(proposal_id).strip().upper()
        res = await self._run(
            lambda: self._client.table("escrow_pending_proposals")
            .select("*")
            .eq("id", pid)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def update_pending_proposal(self, proposal_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        pid = str(proposal_id).strip().upper()
        payload = {**updates, "updated_at": _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("escrow_pending_proposals")
            .update(p)
            .eq("id", pid)
            .execute()
        )
        return res.data[0] if res.data else None

    # -- Per-Group Smart Agent Profiles & Rule Versions --

    async def get_group_agent_profile(self, group_chat_id: int) -> dict[str, Any] | None:
        gid = int(group_chat_id)
        res = await self._run(
            lambda: self._client.table("group_agent_profiles")
            .select("*")
            .eq("group_chat_id", gid)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    async def upsert_group_agent_profile(self, group_chat_id: int, updates: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        payload = {"group_chat_id": int(group_chat_id), **updates, "updated_at": now}
        res = await self._run(
            lambda p=payload: self._client.table("group_agent_profiles")
            .upsert(p, on_conflict="group_chat_id")
            .execute()
        )
        return res.data[0] if res.data else payload

    async def create_group_rule_version(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = {**row, "created_at": row.get("created_at") or _now_iso()}
        res = await self._run(
            lambda p=payload: self._client.table("group_agent_rule_versions").insert(p).execute()
        )
        return res.data[0] if res.data else payload

    async def list_group_rule_versions(self, group_chat_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
        gid = int(group_chat_id)
        res = await self._run(
            lambda: self._client.table("group_agent_rule_versions")
            .select("*")
            .eq("group_chat_id", gid)
            .order("version", desc=True)
            .limit(limit)
            .execute()
        )
        return list(res.data or [])



class InMemoryEscrowStore:
    """In-memory test double implementing the exact SupabaseEscrowStore interface for fast unit tests."""

    def __init__(self) -> None:
        self.admins: dict[int, dict[str, Any]] = {}
        self.deals: dict[str, dict[str, Any]] = {}
        self.used_trx: dict[str, dict[str, Any]] = {}
        self.warnings: list[dict[str, Any]] = []
        self.mutes: list[dict[str, Any]] = []
        self.bans: list[dict[str, Any]] = []
        self.scammers: list[dict[str, Any]] = []
        self.audit_logs: list[dict[str, Any]] = []
        self.ratings: list[dict[str, Any]] = []
        self.dispute_votes: list[dict[str, Any]] = []
        self.payment_matches: list[dict[str, Any]] = []
        self.group_settings: dict[int, dict[str, Any]] = {}
        self.group_notes: dict[tuple[int, str], dict[str, Any]] = {}
        self.group_filters: dict[tuple[int, str], dict[str, Any]] = {}
        self.captchas: list[dict[str, Any]] = []
        self.federations: dict[str, dict[str, Any]] = {}
        self._seq = 0

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    async def upsert_escrow_admin(self, row: dict[str, Any]) -> dict[str, Any]:
        uid = int(row["telegram_user_id"])
        existing = self.admins.get(uid, {})
        now = _now_iso()
        merged = {
            "status": "offline",
            "max_active_deals": 5,
            "max_deal_amount": 100000.0,
            "fee_share_percent": 50.0,
            "is_active": True,
            "rr_last_assigned_at": None,
            "pending_wallet_change": None,
            "created_at": existing.get("created_at") or now,
            **existing,
            **row,
            "telegram_user_id": uid,
            "updated_at": now,
        }
        self.admins[uid] = copy.deepcopy(merged)
        return copy.deepcopy(merged)

    async def get_escrow_admin(self, telegram_user_id: int) -> dict[str, Any] | None:
        row = self.admins.get(int(telegram_user_id))
        return copy.deepcopy(row) if row else None

    async def list_escrow_admins(self, *, only_active: bool = True) -> list[dict[str, Any]]:
        out = [copy.deepcopy(a) for a in self.admins.values() if not only_active or a.get("is_active", True)]
        out.sort(key=lambda x: int(x["telegram_user_id"]))
        return out

    async def update_escrow_admin(self, telegram_user_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        uid = int(telegram_user_id)
        if uid not in self.admins:
            return None
        self.admins[uid].update(copy.deepcopy(updates))
        self.admins[uid]["updated_at"] = _now_iso()
        return copy.deepcopy(self.admins[uid])

    async def create_deal(self, row: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        rec = {
            "declined_admin_ids": [],
            "scammer_flagged": False,
            "scammer_flag_details": None,
            "created_at": row.get("created_at") or now,
            "updated_at": now,
            **copy.deepcopy(row),
        }
        self.deals[rec["id"]] = rec
        return copy.deepcopy(rec)

    async def get_deal(self, deal_id: str) -> dict[str, Any] | None:
        rec = self.deals.get(str(deal_id).strip().upper())
        return copy.deepcopy(rec) if rec else None

    async def update_deal(self, deal_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        did = str(deal_id).strip().upper()
        if did not in self.deals:
            return None
        self.deals[did].update(copy.deepcopy(updates))
        self.deals[did]["updated_at"] = _now_iso()
        return copy.deepcopy(self.deals[did])

    async def list_deals(
        self,
        *,
        status: str | None = None,
        admin_id: int | None = None,
        user_id: int | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        out = []
        for d in self.deals.values():
            if status and d.get("status") != status:
                continue
            if admin_id is not None and d.get("assigned_admin_id") != int(admin_id):
                continue
            if user_id is not None and int(user_id) not in (int(d.get("buyer_id") or 0), int(d.get("seller_id") or 0)):
                continue
            out.append(copy.deepcopy(d))
        out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return out[:limit]

    async def is_trx_id_used(self, trx_id_norm: str) -> dict[str, Any] | None:
        rec = self.used_trx.get(trx_id_norm)
        return copy.deepcopy(rec) if rec else None

    async def record_trx_id(self, trx_id_norm: str, deal_id: str, kind: str, submitted_by: int) -> dict[str, Any]:
        if trx_id_norm in self.used_trx:
            raise ValueError(f"Duplicate TrxID: {trx_id_norm}")
        rec = {
            "trx_id_norm": trx_id_norm,
            "deal_id": deal_id,
            "kind": kind,
            "submitted_by": int(submitted_by),
            "created_at": _now_iso(),
        }
        self.used_trx[trx_id_norm] = rec
        return copy.deepcopy(rec)

    async def create_warning(self, row: dict[str, Any]) -> dict[str, Any]:
        rec = {
            "id": self._next_id(),
            "is_active": True,
            "appeal_status": "none",
            "appeal_text": None,
            "appeal_resolved_by": None,
            "created_at": row.get("created_at") or _now_iso(),
            **copy.deepcopy(row),
        }
        self.warnings.append(rec)
        return copy.deepcopy(rec)

    async def get_warning(self, warning_id: int) -> dict[str, Any] | None:
        for w in self.warnings:
            if int(w["id"]) == int(warning_id):
                return copy.deepcopy(w)
        return None

    async def list_warnings(
        self, group_chat_id: int, target_user_id: int | None = None, *, only_active: bool = True
    ) -> list[dict[str, Any]]:
        out = [
            copy.deepcopy(w)
            for w in self.warnings
            if int(w["group_chat_id"]) == int(group_chat_id)
            and (target_user_id is None or int(w["target_user_id"]) == int(target_user_id))
            and (not only_active or w.get("is_active", True))
        ]
        out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return out

    async def update_warning(self, warning_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        for w in self.warnings:
            if int(w["id"]) == int(warning_id):
                w.update(copy.deepcopy(updates))
                return copy.deepcopy(w)
        return None

    async def create_mute(self, row: dict[str, Any]) -> dict[str, Any]:
        rec = {
            "id": self._next_id(),
            "is_active": True,
            "unmuted_at": None,
            "created_at": row.get("created_at") or _now_iso(),
            **copy.deepcopy(row),
        }
        self.mutes.append(rec)
        return copy.deepcopy(rec)

    async def list_active_mutes(self, group_chat_id: int | None = None) -> list[dict[str, Any]]:
        out = [
            copy.deepcopy(m)
            for m in self.mutes
            if m.get("is_active", True)
            and (group_chat_id is None or int(m["group_chat_id"]) == int(group_chat_id))
        ]
        out.sort(key=lambda x: str(x.get("unmute_at") or ""))
        return out

    async def update_mute(self, mute_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        for m in self.mutes:
            if int(m["id"]) == int(mute_id):
                m.update(copy.deepcopy(updates))
                return copy.deepcopy(m)
        return None

    async def create_ban(self, row: dict[str, Any]) -> dict[str, Any]:
        rec = {
            "id": self._next_id(),
            "is_active": True,
            "unbanned_by": None,
            "unbanned_at": None,
            "created_at": row.get("created_at") or _now_iso(),
            **copy.deepcopy(row),
        }
        self.bans.append(rec)
        return copy.deepcopy(rec)

    async def list_bans(
        self, group_chat_id: int | None = None, *, only_active: bool = True
    ) -> list[dict[str, Any]]:
        out = [
            copy.deepcopy(b)
            for b in self.bans
            if (group_chat_id is None or int(b["group_chat_id"]) == int(group_chat_id))
            and (not only_active or b.get("is_active", True))
        ]
        out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return out

    async def update_ban(self, ban_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        for b in self.bans:
            if int(b["id"]) == int(ban_id):
                b.update(copy.deepcopy(updates))
                return copy.deepcopy(b)
        return None

    async def create_scammer(self, row: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        rec = {
            "id": self._next_id(),
            "is_active": True,
            "username_history": [],
            "wallet_numbers": [],
            "created_at": now,
            "updated_at": now,
            **copy.deepcopy(row),
        }
        self.scammers.append(rec)
        return copy.deepcopy(rec)

    async def list_scammers(self, *, only_active: bool = True) -> list[dict[str, Any]]:
        return [copy.deepcopy(s) for s in self.scammers if not only_active or s.get("is_active", True)]

    async def update_scammer(self, scammer_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        for s in self.scammers:
            if int(s["id"]) == int(scammer_id):
                s.update(copy.deepcopy(updates))
                s["updated_at"] = _now_iso()
                return copy.deepcopy(s)
        return None

    async def create_audit_log(self, row: dict[str, Any]) -> dict[str, Any]:
        rec = {
            "id": self._next_id(),
            "created_at": row.get("created_at") or _now_iso(),
            **copy.deepcopy(row),
        }
        self.audit_logs.append(rec)
        return copy.deepcopy(rec)

    async def list_audit_logs(self, *, limit: int = 50, entity_id: str | None = None) -> list[dict[str, Any]]:
        out = [
            copy.deepcopy(a)
            for a in self.audit_logs
            if not entity_id or str(a.get("entity_id") or "") == str(entity_id)
        ]
        out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return out[:limit]

    # -- Phase 2: Ratings --

    async def create_rating(self, row: dict[str, Any]) -> dict[str, Any]:
        for r in self.ratings:
            if (
                str(r["deal_id"]).upper() == str(row["deal_id"]).upper()
                and int(r["rater_id"]) == int(row["rater_id"])
                and int(r["target_user_id"]) == int(row["target_user_id"])
            ):
                raise ValueError("Duplicate rating for this deal and target.")
        rec = {"id": self._next_id(), "created_at": row.get("created_at") or _now_iso(), **copy.deepcopy(row)}
        self.ratings.append(rec)
        return copy.deepcopy(rec)

    async def list_ratings_for_user(self, target_user_id: int, *, limit: int = 50) -> list[dict[str, Any]]:
        uid = int(target_user_id)
        out = [copy.deepcopy(r) for r in self.ratings if int(r["target_user_id"]) == uid]
        out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return out[:limit]

    async def list_ratings_for_deal(self, deal_id: str) -> list[dict[str, Any]]:
        did = str(deal_id).strip().upper()
        return [copy.deepcopy(r) for r in self.ratings if str(r["deal_id"]).upper() == did]

    # -- Phase 2: Dispute Votes --

    async def create_dispute_vote(self, row: dict[str, Any]) -> dict[str, Any]:
        did = str(row["deal_id"]).strip().upper()
        vid = int(row["voter_id"])
        for idx, v in enumerate(self.dispute_votes):
            if str(v["deal_id"]).upper() == did and int(v["voter_id"]) == vid:
                updated = {**v, **copy.deepcopy(row), "deal_id": did, "voter_id": vid}
                self.dispute_votes[idx] = updated
                return copy.deepcopy(updated)
        rec = {
            "id": self._next_id(),
            "created_at": row.get("created_at") or _now_iso(),
            **copy.deepcopy(row),
            "deal_id": did,
            "voter_id": vid,
        }
        self.dispute_votes.append(rec)
        return copy.deepcopy(rec)

    async def list_dispute_votes(self, deal_id: str) -> list[dict[str, Any]]:
        did = str(deal_id).strip().upper()
        return [copy.deepcopy(v) for v in self.dispute_votes if str(v["deal_id"]).upper() == did]

    # -- Phase 2: SMS / Notification Payment Match Suggestions --

    async def create_payment_match(self, row: dict[str, Any]) -> dict[str, Any]:
        rec = {"id": self._next_id(), "created_at": row.get("created_at") or _now_iso(), **copy.deepcopy(row)}
        self.payment_matches.append(rec)
        return copy.deepcopy(rec)

    async def list_payment_matches(self, admin_id: int, *, limit: int = 30) -> list[dict[str, Any]]:
        aid = int(admin_id)
        out = [copy.deepcopy(m) for m in self.payment_matches if int(m["admin_id"]) == aid]
        out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return out[:limit]

    # -- Phase 2: Group Settings --

    async def get_group_settings(self, group_chat_id: int) -> dict[str, Any] | None:
        row = self.group_settings.get(int(group_chat_id))
        return copy.deepcopy(row) if row else None

    async def upsert_group_settings(self, group_chat_id: int, updates: dict[str, Any]) -> dict[str, Any]:
        gid = int(group_chat_id)
        base = self.group_settings.get(
            gid,
            {
                "group_chat_id": gid,
                "welcome_text": None,
                "rules_text": None,
                "antiflood_enabled": True,
                "antiflood_limit": 5,
                "antiflood_window_sec": 8,
                "link_lock": False,
                "forward_lock": False,
                "captcha_enabled": False,
                "federation_id": None,
                "context_ai_enabled": True,
            },
        )
        merged = {**base, **copy.deepcopy(updates), "group_chat_id": gid, "updated_at": _now_iso()}
        self.group_settings[gid] = merged
        return copy.deepcopy(merged)

    # -- Phase 2: Group Notes --

    async def upsert_group_note(self, row: dict[str, Any]) -> dict[str, Any]:
        key = (int(row["group_chat_id"]), str(row["note_name"]).strip().lower())
        rec = {**copy.deepcopy(row), "note_name": key[1], "updated_at": _now_iso()}
        self.group_notes[key] = rec
        return copy.deepcopy(rec)

    async def get_group_note(self, group_chat_id: int, note_name: str) -> dict[str, Any] | None:
        rec = self.group_notes.get((int(group_chat_id), str(note_name).strip().lower()))
        return copy.deepcopy(rec) if rec else None

    async def list_group_notes(self, group_chat_id: int) -> list[dict[str, Any]]:
        gid = int(group_chat_id)
        out = [copy.deepcopy(v) for (g, _), v in self.group_notes.items() if g == gid]
        out.sort(key=lambda x: str(x["note_name"]))
        return out

    async def delete_group_note(self, group_chat_id: int, note_name: str) -> bool:
        return self.group_notes.pop((int(group_chat_id), str(note_name).strip().lower()), None) is not None

    # -- Phase 2: Group Filters --

    async def upsert_group_filter(self, row: dict[str, Any]) -> dict[str, Any]:
        key = (int(row["group_chat_id"]), str(row["keyword"]).strip().lower())
        rec = {
            **copy.deepcopy(row),
            "keyword": key[1],
            "is_active": True,
            "created_at": row.get("created_at") or _now_iso(),
        }
        self.group_filters[key] = rec
        return copy.deepcopy(rec)

    async def list_group_filters(self, group_chat_id: int, *, only_active: bool = True) -> list[dict[str, Any]]:
        gid = int(group_chat_id)
        out = [
            copy.deepcopy(v)
            for (g, _), v in self.group_filters.items()
            if g == gid and (not only_active or v.get("is_active", True))
        ]
        out.sort(key=lambda x: str(x["keyword"]))
        return out

    async def delete_group_filter(self, group_chat_id: int, keyword: str) -> bool:
        return self.group_filters.pop((int(group_chat_id), str(keyword).strip().lower()), None) is not None

    # -- Phase 2: Captcha --

    async def create_captcha(self, row: dict[str, Any]) -> dict[str, Any]:
        rec = {"id": self._next_id(), "created_at": row.get("created_at") or _now_iso(), **copy.deepcopy(row)}
        self.captchas.append(rec)
        return copy.deepcopy(rec)

    async def get_pending_captcha(self, group_chat_id: int, user_id: int) -> dict[str, Any] | None:
        gid, uid = int(group_chat_id), int(user_id)
        matches = [
            c
            for c in self.captchas
            if int(c["group_chat_id"]) == gid and int(c["user_id"]) == uid and c.get("status") == "pending"
        ]
        return copy.deepcopy(matches[-1]) if matches else None

    async def update_captcha(self, captcha_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        for c in self.captchas:
            if int(c["id"]) == int(captcha_id):
                c.update(copy.deepcopy(updates))
                return copy.deepcopy(c)
        return None

    # -- Phase 2: Federations --

    async def create_federation(self, row: dict[str, Any]) -> dict[str, Any]:
        fid = str(row["id"]).strip()
        rec = {
            "linked_group_ids": [],
            "created_at": row.get("created_at") or _now_iso(),
            **copy.deepcopy(row),
            "id": fid,
        }
        self.federations[fid] = rec
        return copy.deepcopy(rec)

    async def get_federation(self, federation_id: str) -> dict[str, Any] | None:
        rec = self.federations.get(str(federation_id).strip())
        return copy.deepcopy(rec) if rec else None

    async def update_federation(self, federation_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        fid = str(federation_id).strip()
        if fid not in self.federations:
            return None
        self.federations[fid].update(copy.deepcopy(updates))
        return copy.deepcopy(self.federations[fid])

    async def list_federations(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(f) for f in self.federations.values()]

    # -- AI-First: Pending Deal Proposals --

    async def create_pending_proposal(self, row: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(self, "pending_proposals"):
            self.pending_proposals: dict[str, dict[str, Any]] = {}
        now = _now_iso()
        pid = str(row["id"]).strip().upper()
        rec = {
            "status": "pending",
            "created_at": row.get("created_at") or now,
            "updated_at": now,
            **copy.deepcopy(row),
            "id": pid,
        }
        self.pending_proposals[pid] = rec
        return copy.deepcopy(rec)

    async def get_pending_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        props = getattr(self, "pending_proposals", {})
        rec = props.get(str(proposal_id).strip().upper())
        return copy.deepcopy(rec) if rec else None

    async def update_pending_proposal(self, proposal_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        props = getattr(self, "pending_proposals", {})
        pid = str(proposal_id).strip().upper()
        if pid not in props:
            return None
        props[pid].update(copy.deepcopy(updates))
        props[pid]["updated_at"] = _now_iso()
        return copy.deepcopy(props[pid])

    # -- Per-Group Smart Agent Profiles & Rule Versions --

    async def get_group_agent_profile(self, group_chat_id: int) -> dict[str, Any] | None:
        profiles = getattr(self, "group_agent_profiles", {})
        rec = profiles.get(int(group_chat_id))
        return copy.deepcopy(rec) if rec else None

    async def upsert_group_agent_profile(self, group_chat_id: int, updates: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(self, "group_agent_profiles"):
            self.group_agent_profiles: dict[int, dict[str, Any]] = {}
        gid = int(group_chat_id)
        now = _now_iso()
        base = self.group_agent_profiles.get(
            gid,
            {
                "group_chat_id": gid,
                "group_title": None,
                "group_username": None,
                "purpose": "buy_sell",
                "language_pref": "auto",
                "tone": "warm_smart",
                "welcome_text": None,
                "rules_text": None,
                "structured_rules": {},
                "knowledge_faq": [],
                "rules_version": 1,
                "updated_by": None,
                "created_at": now,
            },
        )
        merged = {**base, **copy.deepcopy(updates), "group_chat_id": gid, "updated_at": now}
        self.group_agent_profiles[gid] = merged
        return copy.deepcopy(merged)

    async def create_group_rule_version(self, row: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(self, "group_rule_versions"):
            self.group_rule_versions: list[dict[str, Any]] = []
        rec = {"id": self._next_id(), "created_at": row.get("created_at") or _now_iso(), **copy.deepcopy(row)}
        self.group_rule_versions.append(rec)
        return copy.deepcopy(rec)

    async def list_group_rule_versions(self, group_chat_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
        versions = getattr(self, "group_rule_versions", [])
        gid = int(group_chat_id)
        out = [copy.deepcopy(v) for v in versions if int(v["group_chat_id"]) == gid]
        out.sort(key=lambda x: int(x.get("version") or 0), reverse=True)
        return out[:limit]

