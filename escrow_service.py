from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, Iterable

from config import ADMIN_USER_IDS

logger = logging.getLogger("nexapilot.escrow_service")

# ---------------------------------------------------------------------------
# Constants & Strict State Machine
# ---------------------------------------------------------------------------

VALID_ADMIN_STATUSES: frozenset[str] = frozenset({"online", "offline", "busy"})
VALID_PAYMENT_METHODS: frozenset[str] = frozenset({"bkash", "nagad"})

# Deal statuses where funds are currently held by the assigned admin
FUNDS_HELD_STATUSES: frozenset[str] = frozenset(
    {"admin_approved", "delivered", "buyer_confirmed", "disputed"}
)
ACTIVE_DEAL_STATUSES: frozenset[str] = frozenset(
    {
        "created",
        "admin_assigned",
        "awaiting_payment",
        "payment_submitted",
        "admin_approved",
        "delivered",
        "buyer_confirmed",
        "released",
        "disputed",
    }
)

VALID_DEAL_TRANSITIONS: dict[str, frozenset[str]] = {
    "created": frozenset({"admin_assigned", "cancelled", "expired"}),
    "admin_assigned": frozenset({"awaiting_payment", "created", "cancelled", "expired"}),
    "awaiting_payment": frozenset({"payment_submitted", "cancelled", "expired"}),
    "payment_submitted": frozenset({"admin_approved", "awaiting_payment", "disputed", "cancelled"}),
    "admin_approved": frozenset({"delivered", "buyer_confirmed", "disputed", "refunded"}),
    "delivered": frozenset({"buyer_confirmed", "disputed", "refunded"}),
    "buyer_confirmed": frozenset({"released", "disputed"}),
    "released": frozenset({"completed", "disputed"}),
    "disputed": frozenset({"refunded", "released", "completed", "cancelled"}),
    "completed": frozenset(),
    "refunded": frozenset(),
    "cancelled": frozenset(),
    "expired": frozenset(),
}

DEFAULT_ADMIN_OFFER_TIMEOUT_MINUTES = 5
DEFAULT_FEE_PERCENT = 2.0  # 2% default escrow fee (can be overridden per deal)
BD_WALLET_RE = re.compile(r"^(?:\+?88)?(01[3-9]\d{8})$")
TRX_ID_RE = re.compile(r"^[A-Z0-9_-]{6,32}$")


class EscrowPermissionError(PermissionError):
    """Raised when a non-owner or unauthorized user invokes a restricted escrow action."""


class EscrowValidationError(ValueError):
    """Raised when inputs, state transitions, or TrxID checks fail."""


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


def _money(val: Any) -> float:
    d = Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(d)


def normalize_bd_wallet(raw: str | None) -> str | None:
    """Validate and normalize a Bangladesh bKash/Nagad number (01XXXXXXXXX). Never stores PIN/password."""
    if raw is None or not str(raw).strip():
        return None
    cleaned = re.sub(r"[\s\-()]+", "", str(raw).strip())
    m = BD_WALLET_RE.match(cleaned)
    if not m:
        raise EscrowValidationError(
            f"Invalid BD mobile wallet number '{raw}'. Use 11-digit format like 017XXXXXXXX."
        )
    return m.group(1)


def normalize_trx_id(raw: str | None) -> str:
    """Normalize and validate a bKash/Nagad Transaction ID."""
    cleaned = re.sub(r"\s+", "", str(raw or "").strip()).upper()
    if not cleaned or not TRX_ID_RE.match(cleaned):
        raise EscrowValidationError(
            "Invalid TrxID format. Provide the exact alphanumeric bKash/Nagad Transaction ID (6-32 chars)."
        )
    return cleaned


def _generate_deal_id() -> str:
    return f"NP-{secrets.token_hex(2).upper()}"


class EscrowService:
    """
    Phase 1 Escrow Engine for Bangladeshi Telegram Buy-Sell Groups.
    - Human admins send/receive money manually; NexaPilot handles notifications, state machine,
      anti-replay TrxID checks, scammer screening, ledger accounting, and audit logs.
    - NEVER accepts or stores wallet passwords or PINs.
    - Strictly enforces Owner-Only operations.
    """

    def __init__(
        self,
        store: Any,
        *,
        owner_ids: Iterable[int] | None = None,
        scammer_checker: Callable[..., Any] | None = None,
        offer_timeout_minutes: int = DEFAULT_ADMIN_OFFER_TIMEOUT_MINUTES,
        default_fee_percent: float = DEFAULT_FEE_PERCENT,
    ) -> None:
        self.store = store
        self._owner_ids: set[int] = set(int(x) for x in (owner_ids if owner_ids is not None else ADMIN_USER_IDS))
        self.scammer_checker = scammer_checker
        self.offer_timeout_minutes = max(1, int(offer_timeout_minutes))
        self.default_fee_percent = float(default_fee_percent)

    def is_owner(self, user_id: int) -> bool:
        return int(user_id) in self._owner_ids

    def _require_owner(self, actor_id: int, action_label: str) -> None:
        if not self.is_owner(actor_id):
            raise EscrowPermissionError(
                f"Owner-only action denied: '{action_label}' can only be executed by the group/bot Owner."
            )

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
            logger.warning("Failed to write escrow audit log (%s): %s", action, exc)

    def _assert_transition(self, current_status: str, next_status: str) -> None:
        allowed = VALID_DEAL_TRANSITIONS.get(current_status, frozenset())
        if next_status not in allowed:
            raise EscrowValidationError(
                f"Invalid deal state transition: '{current_status}' -> '{next_status}'."
            )

    # -----------------------------------------------------------------------
    # 1. Admin Registry (Owner-Managed; Wallet Changes Require Owner Approval)
    # -----------------------------------------------------------------------

    async def register_admin(
        self,
        *,
        owner_id: int,
        telegram_user_id: int,
        username: str | None = None,
        display_name: str | None = None,
        bkash_number: str | None = None,
        nagad_number: str | None = None,
        max_active_deals: int = 5,
        max_deal_amount: float = 100000.0,
        fee_share_percent: float = 50.0,
        status: str = "offline",
    ) -> dict[str, Any]:
        self._require_owner(owner_id, "register_admin")
        st = status.strip().lower()
        if st not in VALID_ADMIN_STATUSES:
            raise EscrowValidationError(f"Invalid status '{status}'. Use online, offline, or busy.")
        if not (0.0 <= float(fee_share_percent) <= 100.0):
            raise EscrowValidationError("fee_share_percent must be between 0 and 100.")
        bkash = normalize_bd_wallet(bkash_number)
        nagad = normalize_bd_wallet(nagad_number)
        if not bkash and not nagad:
            raise EscrowValidationError("Provide at least one wallet number (bKash or Nagad).")

        row = await self.store.upsert_escrow_admin(
            {
                "telegram_user_id": int(telegram_user_id),
                "username": (username or "").strip().lstrip("@") or None,
                "display_name": (display_name or "").strip() or None,
                "bkash_number": bkash,
                "nagad_number": nagad,
                "status": st,
                "max_active_deals": max(1, int(max_active_deals)),
                "max_deal_amount": _money(max(1.0, float(max_deal_amount))),
                "fee_share_percent": _money(fee_share_percent),
                "is_active": True,
            }
        )
        await self._audit(
            actor_user_id=owner_id,
            actor_role="owner",
            action="register_admin",
            entity_type="admin",
            entity_id=str(telegram_user_id),
            details={"bkash": bkash, "nagad": nagad, "fee_share_percent": float(fee_share_percent)},
        )
        return row

    async def set_admin_status(
        self, *, actor_id: int, admin_id: int, status: str
    ) -> dict[str, Any]:
        if int(actor_id) != int(admin_id) and not self.is_owner(actor_id):
            raise EscrowPermissionError("Only the admin themselves or the Owner can change admin status.")
        st = status.strip().lower()
        if st not in VALID_ADMIN_STATUSES:
            raise EscrowValidationError("Status must be 'online', 'offline', or 'busy'.")
        adm = await self.store.get_escrow_admin(admin_id)
        if not adm or not adm.get("is_active", True):
            raise EscrowValidationError("Escrow admin not found or inactive.")
        updated = await self.store.update_escrow_admin(admin_id, {"status": st})
        await self._audit(
            actor_user_id=actor_id,
            actor_role="owner" if self.is_owner(actor_id) else "admin",
            action="set_admin_status",
            entity_type="admin",
            entity_id=str(admin_id),
            details={"status": st},
        )
        return updated or adm

    async def request_wallet_change(
        self,
        *,
        admin_id: int,
        bkash_number: str | None = None,
        nagad_number: str | None = None,
    ) -> dict[str, Any]:
        """Admins CANNOT change wallet numbers silently — submits pending request for Owner approval."""
        adm = await self.store.get_escrow_admin(admin_id)
        if not adm or not adm.get("is_active", True):
            raise EscrowValidationError("Escrow admin not found.")
        new_bkash = normalize_bd_wallet(bkash_number) if bkash_number is not None else adm.get("bkash_number")
        new_nagad = normalize_bd_wallet(nagad_number) if nagad_number is not None else adm.get("nagad_number")
        if not new_bkash and not new_nagad:
            raise EscrowValidationError("At least one wallet number (bKash or Nagad) must remain set.")

        pending = {
            "bkash_number": new_bkash,
            "nagad_number": new_nagad,
            "requested_at": _now_utc().isoformat(),
        }
        updated = await self.store.update_escrow_admin(admin_id, {"pending_wallet_change": pending})
        await self._audit(
            actor_user_id=admin_id,
            actor_role="admin",
            action="request_wallet_change",
            entity_type="admin",
            entity_id=str(admin_id),
            details=pending,
        )
        return updated or adm

    async def review_wallet_change(
        self, *, owner_id: int, admin_id: int, approve: bool
    ) -> dict[str, Any]:
        """OWNER-ONLY: Approve or reject an admin's pending bKash/Nagad wallet change."""
        self._require_owner(owner_id, "review_wallet_change")
        adm = await self.store.get_escrow_admin(admin_id)
        if not adm:
            raise EscrowValidationError("Escrow admin not found.")
        pending = adm.get("pending_wallet_change")
        if not isinstance(pending, dict):
            raise EscrowValidationError("No pending wallet change request for this admin.")

        if approve:
            updates = {
                "bkash_number": pending.get("bkash_number"),
                "nagad_number": pending.get("nagad_number"),
                "pending_wallet_change": None,
            }
        else:
            updates = {"pending_wallet_change": None}

        updated = await self.store.update_escrow_admin(admin_id, updates)
        await self._audit(
            actor_user_id=owner_id,
            actor_role="owner",
            action="approve_wallet_change" if approve else "reject_wallet_change",
            entity_type="admin",
            entity_id=str(admin_id),
            details={"approved": approve, "requested": pending},
        )
        return updated or adm

    async def list_online_admins(self) -> list[dict[str, Any]]:
        admins = await self.store.list_escrow_admins(only_active=True)
        return [a for a in admins if a.get("status") == "online"]

    # -----------------------------------------------------------------------
    # 2 & 3. Deal Creation, Scammer Screening & Admin Selection / Reassignment
    # -----------------------------------------------------------------------

    async def _count_admin_active_deals(self, admin_id: int) -> int:
        deals = await self.store.list_deals(admin_id=admin_id, limit=200)
        return sum(1 for d in deals if d.get("status") in ACTIVE_DEAL_STATUSES)

    async def _pick_eligible_admin(
        self,
        *,
        amount: float,
        buyer_id: int,
        seller_id: int,
        preferred_admin_id: int | None = None,
        exclude_ids: Iterable[int] = (),
    ) -> dict[str, Any] | None:
        excluded = {int(x) for x in exclude_ids} | {int(buyer_id), int(seller_id)}
        online = await self.list_online_admins()

        async def _is_eligible(adm: dict[str, Any]) -> bool:
            aid = int(adm["telegram_user_id"])
            if aid in excluded:
                return False
            if amount > float(adm.get("max_deal_amount") or 0):
                return False
            if not (adm.get("bkash_number") or adm.get("nagad_number")):
                return False
            active_cnt = await self._count_admin_active_deals(aid)
            return active_cnt < int(adm.get("max_active_deals") or 1)

        if preferred_admin_id is not None:
            cand = next((a for a in online if int(a["telegram_user_id"]) == int(preferred_admin_id)), None)
            if cand and await _is_eligible(cand):
                return cand
            return None

        # Round-robin: oldest rr_last_assigned_at first (None = never assigned -> highest priority)
        sorted_online = sorted(
            online,
            key=lambda a: (
                0 if not a.get("rr_last_assigned_at") else 1,
                str(a.get("rr_last_assigned_at") or ""),
                int(a["telegram_user_id"]),
            ),
        )
        for adm in sorted_online:
            if await _is_eligible(adm):
                return adm
        return None

    async def create_deal(
        self,
        *,
        group_chat_id: int | None,
        buyer_id: int,
        seller_id: int,
        item_description: str,
        amount: float,
        buyer_username: str | None = None,
        seller_username: str | None = None,
        fee_amount: float | None = None,
        preferred_admin_id: int | None = None,
        buyer_wallet: str | None = None,
        seller_wallet: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a new escrow deal:
        1. Screens BOTH buyer & seller against scammer_registry first; if matched, halts deal & returns scammer_alert=True.
        2. Selects online admin (manual pick OR round-robin) and transitions created -> admin_assigned with timeout.
        """
        if int(buyer_id) == int(seller_id):
            raise EscrowValidationError("Buyer and seller cannot be the same user.")
        amt = _money(amount)
        if amt <= 0:
            raise EscrowValidationError("Deal amount must be greater than 0.")
        desc = str(item_description or "").strip()[:400]
        if not desc:
            raise EscrowValidationError("Item description cannot be empty.")

        fee = _money(fee_amount) if fee_amount is not None else _money(amt * (self.default_fee_percent / 100.0))
        if fee < 0 or fee >= amt:
            raise EscrowValidationError("Fee must be >= 0 and less than deal amount.")
        seller_payout = _money(amt - fee)

        # Generate unique NP-xxxx ID
        deal_id = _generate_deal_id()
        for _ in range(8):
            if await self.store.get_deal(deal_id) is None:
                break
            deal_id = _generate_deal_id()

        # Mandatory Scammer Screening on BOTH parties before proceeding
        scammer_matches: list[dict[str, Any]] = []
        if self.scammer_checker is not None:
            b_hits = await self.scammer_checker(
                telegram_user_id=buyer_id, username=buyer_username, wallet_number=buyer_wallet
            )
            s_hits = await self.scammer_checker(
                telegram_user_id=seller_id, username=seller_username, wallet_number=seller_wallet
            )
            for h in b_hits:
                scammer_matches.append({"party": "buyer", "record": h})
            for h in s_hits:
                scammer_matches.append({"party": "seller", "record": h})

        if scammer_matches:
            halted = await self.store.create_deal(
                {
                    "id": deal_id,
                    "group_chat_id": group_chat_id,
                    "buyer_id": int(buyer_id),
                    "buyer_username": (buyer_username or "").lstrip("@") or None,
                    "seller_id": int(seller_id),
                    "seller_username": (seller_username or "").lstrip("@") or None,
                    "item_description": desc,
                    "amount": amt,
                    "fee_amount": fee,
                    "seller_payout": seller_payout,
                    "admin_fee_share": 0.0,
                    "owner_fee_share": 0.0,
                    "assigned_admin_id": None,
                    "selection_mode": "manual" if preferred_admin_id else "round_robin",
                    "status": "cancelled",
                    "scammer_flagged": True,
                    "scammer_flag_details": scammer_matches,
                }
            )
            await self._audit(
                actor_user_id=buyer_id,
                actor_role="system",
                action="deal_halted_scammer_match",
                entity_type="deal",
                entity_id=deal_id,
                details={"matches_count": len(scammer_matches), "parties": [m["party"] for m in scammer_matches]},
            )
            return {
                "ok": False,
                "scammer_alert": True,
                "deal": halted,
                "matches": scammer_matches,
                "message": "Deal halted! One of the parties matched the Scammer Registry. Admins have been alerted.",
            }

        # Select Admin (manual online pick or round-robin)
        chosen = await self._pick_eligible_admin(
            amount=amt,
            buyer_id=buyer_id,
            seller_id=seller_id,
            preferred_admin_id=preferred_admin_id,
        )
        if chosen is None:
            raise EscrowValidationError(
                "No eligible online escrow admin is currently available for this deal amount/selection."
            )

        admin_uid = int(chosen["telegram_user_id"])
        share_pct = float(chosen.get("fee_share_percent") or 50.0)
        admin_share = _money(fee * (share_pct / 100.0))
        owner_share = _money(fee - admin_share)
        offer_exp = (_now_utc() + timedelta(minutes=self.offer_timeout_minutes)).isoformat()

        # Create in 'created' -> immediately transition to 'admin_assigned'
        deal = await self.store.create_deal(
            {
                "id": deal_id,
                "group_chat_id": group_chat_id,
                "buyer_id": int(buyer_id),
                "buyer_username": (buyer_username or "").lstrip("@") or None,
                "seller_id": int(seller_id),
                "seller_username": (seller_username or "").lstrip("@") or None,
                "item_description": desc,
                "amount": amt,
                "fee_amount": fee,
                "seller_payout": seller_payout,
                "admin_fee_share": admin_share,
                "owner_fee_share": owner_share,
                "assigned_admin_id": admin_uid,
                "selection_mode": "manual" if preferred_admin_id else "round_robin",
                "declined_admin_ids": [],
                "admin_offer_expires_at": offer_exp,
                "status": "admin_assigned",
            }
        )
        await self.store.update_escrow_admin(admin_uid, {"rr_last_assigned_at": _now_utc().isoformat()})
        await self._audit(
            actor_user_id=buyer_id,
            actor_role="buyer",
            action="create_deal",
            entity_type="deal",
            entity_id=deal_id,
            details={"amount": amt, "fee": fee, "assigned_admin_id": admin_uid},
        )
        return {
            "ok": True,
            "scammer_alert": False,
            "deal": deal,
            "assigned_admin": chosen,
        }

    async def respond_to_deal_offer(
        self, *, deal_id: str, admin_id: int, accept: bool
    ) -> dict[str, Any]:
        """Assigned admin accepts (-> awaiting_payment + shows ONLY their wallet) or declines (auto-reassigns)."""
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if deal["status"] != "admin_assigned":
            raise EscrowValidationError(f"Deal {deal_id} is not awaiting admin acceptance (status={deal['status']}).")
        if int(deal.get("assigned_admin_id") or 0) != int(admin_id):
            raise EscrowPermissionError("Only the currently assigned admin can respond to this deal offer.")

        adm = await self.store.get_escrow_admin(admin_id)
        if accept:
            self._assert_transition(deal["status"], "awaiting_payment")
            wallets = {
                "bkash": adm.get("bkash_number") if adm else None,
                "nagad": adm.get("nagad_number") if adm else None,
            }
            wallet_summary = " / ".join(
                f"{k.upper()}: {v}" for k, v in wallets.items() if v
            )
            updated = await self.store.update_deal(
                deal_id,
                {
                    "status": "awaiting_payment",
                    "payment_wallet_shown": wallet_summary,
                    "admin_offer_expires_at": None,
                },
            )
            await self._audit(
                actor_user_id=admin_id,
                actor_role="admin",
                action="admin_accept_deal",
                entity_type="deal",
                entity_id=deal_id,
                details={"wallet_shown": wallet_summary},
            )
            return {
                "ok": True,
                "action": "accepted",
                "deal": updated,
                "payment_instructions": {
                    "deal_id": deal["id"],
                    "amount": float(deal["amount"]),
                    "bkash_number": wallets["bkash"],
                    "nagad_number": wallets["nagad"],
                    "reference": deal["id"],
                    "warning": "Send ONLY to this assigned admin's wallet and put the Deal ID in Reference. Screenshots are NOT accepted; submit your exact TrxID.",
                },
            }

        # Declined -> reassign to next eligible online admin
        return await self._reassign_deal_admin(deal, declined_admin_id=admin_id, reason="declined")

    async def _reassign_deal_admin(
        self, deal: dict[str, Any], *, declined_admin_id: int, reason: str
    ) -> dict[str, Any]:
        deal_id = deal["id"]
        declined = list(deal.get("declined_admin_ids") or [])
        if int(declined_admin_id) not in declined:
            declined.append(int(declined_admin_id))

        next_admin = await self._pick_eligible_admin(
            amount=float(deal["amount"]),
            buyer_id=int(deal["buyer_id"]),
            seller_id=int(deal["seller_id"]),
            preferred_admin_id=None,
            exclude_ids=declined,
        )
        if next_admin is None:
            self._assert_transition(deal["status"], "expired")
            updated = await self.store.update_deal(
                deal_id,
                {
                    "status": "expired",
                    "assigned_admin_id": None,
                    "declined_admin_ids": declined,
                    "admin_offer_expires_at": None,
                },
            )
            await self._audit(
                actor_user_id=declined_admin_id,
                actor_role="system" if reason == "timeout" else "admin",
                action=f"deal_{reason}_no_admin_available",
                entity_type="deal",
                entity_id=deal_id,
                details={"declined_admin_ids": declined},
            )
            return {"ok": True, "action": "expired", "deal": updated, "reassigned_admin": None}

        new_aid = int(next_admin["telegram_user_id"])
        fee = float(deal["fee_amount"])
        share_pct = float(next_admin.get("fee_share_percent") or 50.0)
        admin_share = _money(fee * (share_pct / 100.0))
        owner_share = _money(fee - admin_share)
        new_exp = (_now_utc() + timedelta(minutes=self.offer_timeout_minutes)).isoformat()

        updated = await self.store.update_deal(
            deal_id,
            {
                "assigned_admin_id": new_aid,
                "declined_admin_ids": declined,
                "admin_fee_share": admin_share,
                "owner_fee_share": owner_share,
                "admin_offer_expires_at": new_exp,
                "status": "admin_assigned",
            },
        )
        await self.store.update_escrow_admin(new_aid, {"rr_last_assigned_at": _now_utc().isoformat()})
        await self._audit(
            actor_user_id=declined_admin_id,
            actor_role="system" if reason == "timeout" else "admin",
            action=f"deal_reassigned_after_{reason}",
            entity_type="deal",
            entity_id=deal_id,
            details={"previous_admin_id": declined_admin_id, "new_admin_id": new_aid},
        )
        return {"ok": True, "action": "reassigned", "deal": updated, "reassigned_admin": next_admin}

    async def check_expired_admin_offers(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Auto-reassign any admin_assigned deal whose offer timed out."""
        ref_now = now or _now_utc()
        pending = await self.store.list_deals(status="admin_assigned", limit=200)
        results: list[dict[str, Any]] = []
        for deal in pending:
            exp = _parse_iso(deal.get("admin_offer_expires_at"))
            if exp is not None and exp <= ref_now and deal.get("assigned_admin_id"):
                res = await self._reassign_deal_admin(
                    deal, declined_admin_id=int(deal["assigned_admin_id"]), reason="timeout"
                )
                results.append(res)
        return results

    # -----------------------------------------------------------------------
    # 4 & 5. Payment TrxID -> Admin Approve -> Deliver -> Confirm -> Release
    # -----------------------------------------------------------------------

    async def submit_buyer_payment(
        self,
        *,
        deal_id: str,
        buyer_id: int,
        payment_method: str,
        trx_id: str | None,
        has_screenshot_only: bool = False,
    ) -> dict[str, Any]:
        """Buyer submits TrxID. Blocks screenshots without TrxID and blocks duplicate TrxIDs across deals."""
        if has_screenshot_only or not (trx_id and str(trx_id).strip()):
            raise EscrowValidationError(
                "Screenshot is NOT accepted as payment proof. Submit the exact bKash/Nagad TrxID."
            )
        method = str(payment_method or "").strip().lower()
        if method not in VALID_PAYMENT_METHODS:
            raise EscrowValidationError("payment_method must be 'bkash' or 'nagad'.")

        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if int(deal["buyer_id"]) != int(buyer_id):
            raise EscrowPermissionError("Only the deal buyer can submit payment TrxID.")
        self._assert_transition(deal["status"], "payment_submitted")

        norm_trx = normalize_trx_id(trx_id)
        existing_trx = await self.store.is_trx_id_used(norm_trx)
        if existing_trx is not None:
            await self._audit(
                actor_user_id=buyer_id,
                actor_role="buyer",
                action="duplicate_trx_blocked",
                entity_type="deal",
                entity_id=deal_id,
                details={"trx_id": norm_trx, "original_deal_id": existing_trx.get("deal_id")},
            )
            raise EscrowValidationError(
                f"TrxID '{norm_trx}' was already used in deal {existing_trx.get('deal_id')} and is blocked!"
            )

        await self.store.record_trx_id(norm_trx, deal_id, "buyer_payment", buyer_id)
        updated = await self.store.update_deal(
            deal_id,
            {
                "status": "payment_submitted",
                "payment_method": method,
                "payment_trx_id": norm_trx,
                "payment_submitted_at": _now_utc().isoformat(),
            },
        )
        await self._audit(
            actor_user_id=buyer_id,
            actor_role="buyer",
            action="submit_buyer_payment",
            entity_type="deal",
            entity_id=deal_id,
            details={"method": method, "trx_id": norm_trx},
        )
        return {
            "ok": True,
            "deal": updated,
            "notify_admin_id": int(deal["assigned_admin_id"]),
        }

    async def admin_review_payment(
        self, *, deal_id: str, admin_id: int, approve: bool, reason: str = ""
    ) -> dict[str, Any]:
        """ONLY the assigned admin can Approve (money received) or Reject the buyer's TrxID."""
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if int(deal.get("assigned_admin_id") or 0) != int(admin_id):
            raise EscrowPermissionError("Only the assigned escrow admin can approve or reject this payment.")

        if approve:
            self._assert_transition(deal["status"], "admin_approved")
            updated = await self.store.update_deal(
                deal_id,
                {"status": "admin_approved", "admin_approved_at": _now_utc().isoformat()},
            )
            await self._audit(
                actor_user_id=admin_id,
                actor_role="admin",
                action="admin_approve_payment",
                entity_type="deal",
                entity_id=deal_id,
                details={"amount": float(deal["amount"]), "trx_id": deal.get("payment_trx_id")},
            )
            return {
                "ok": True,
                "action": "approved",
                "deal": updated,
                "notify_seller_id": int(deal["seller_id"]),
                "notify_buyer_id": int(deal["buyer_id"]),
            }

        self._assert_transition(deal["status"], "awaiting_payment")
        updated = await self.store.update_deal(
            deal_id,
            {
                "status": "awaiting_payment",
                "payment_trx_id": None,
                "payment_submitted_at": None,
            },
        )
        await self._audit(
            actor_user_id=admin_id,
            actor_role="admin",
            action="admin_reject_payment",
            entity_type="deal",
            entity_id=deal_id,
            details={"reason": reason[:200]},
        )
        return {
            "ok": True,
            "action": "rejected",
            "deal": updated,
            "notify_buyer_id": int(deal["buyer_id"]),
            "reason": reason,
        }

    async def seller_mark_delivered(self, *, deal_id: str, seller_id: int) -> dict[str, Any]:
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if int(deal["seller_id"]) != int(seller_id):
            raise EscrowPermissionError("Only the deal seller can mark the item as delivered.")
        self._assert_transition(deal["status"], "delivered")
        updated = await self.store.update_deal(
            deal_id,
            {"status": "delivered", "delivered_at": _now_utc().isoformat()},
        )
        await self._audit(
            actor_user_id=seller_id,
            actor_role="seller",
            action="seller_mark_delivered",
            entity_type="deal",
            entity_id=deal_id,
        )
        return {"ok": True, "deal": updated, "notify_buyer_id": int(deal["buyer_id"])}

    async def buyer_confirm_delivery(self, *, deal_id: str, buyer_id: int) -> dict[str, Any]:
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if int(deal["buyer_id"]) != int(buyer_id):
            raise EscrowPermissionError("Only the deal buyer can confirm delivery.")
        self._assert_transition(deal["status"], "buyer_confirmed")
        updated = await self.store.update_deal(
            deal_id,
            {"status": "buyer_confirmed", "buyer_confirmed_at": _now_utc().isoformat()},
        )
        await self._audit(
            actor_user_id=buyer_id,
            actor_role="buyer",
            action="buyer_confirm_delivery",
            entity_type="deal",
            entity_id=deal_id,
            details={"seller_payout": float(deal["seller_payout"]), "fee_amount": float(deal["fee_amount"])},
        )
        return {
            "ok": True,
            "deal": updated,
            "notify_admin_id": int(deal["assigned_admin_id"]),
            "seller_payout": float(deal["seller_payout"]),
        }

    async def admin_release_funds(
        self, *, deal_id: str, admin_id: int, release_trx_id: str
    ) -> dict[str, Any]:
        """Assigned admin sends payout manually and submits release_trx_id -> released -> completed."""
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if int(deal.get("assigned_admin_id") or 0) != int(admin_id):
            raise EscrowPermissionError("Only the assigned escrow admin can release funds.")
        self._assert_transition(deal["status"], "released")

        norm_rel = normalize_trx_id(release_trx_id)
        existing_trx = await self.store.is_trx_id_used(norm_rel)
        if existing_trx is not None:
            raise EscrowValidationError(f"Release TrxID '{norm_rel}' was already used in deal {existing_trx.get('deal_id')}.")

        await self.store.record_trx_id(norm_rel, deal_id, "admin_release", admin_id)
        now_iso = _now_utc().isoformat()
        # Step through released -> completed cleanly
        await self.store.update_deal(
            deal_id,
            {"status": "released", "release_trx_id": norm_rel, "released_at": now_iso},
        )
        self._assert_transition("released", "completed")
        completed = await self.store.update_deal(
            deal_id,
            {"status": "completed", "completed_at": now_iso},
        )
        await self._audit(
            actor_user_id=admin_id,
            actor_role="admin",
            action="admin_release_and_complete",
            entity_type="deal",
            entity_id=deal_id,
            details={"release_trx_id": norm_rel, "seller_payout": float(deal["seller_payout"])},
        )
        return {
            "ok": True,
            "deal": completed,
            "notify_seller_id": int(deal["seller_id"]),
            "notify_buyer_id": int(deal["buyer_id"]),
        }

    async def open_dispute(self, *, deal_id: str, actor_id: int, reason: str) -> dict[str, Any]:
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        allowed_actors = {int(deal["buyer_id"]), int(deal["seller_id"])}
        if deal.get("assigned_admin_id"):
            allowed_actors.add(int(deal["assigned_admin_id"]))
        if int(actor_id) not in allowed_actors and not self.is_owner(actor_id):
            raise EscrowPermissionError("Only deal participants, assigned admin, or Owner can open a dispute.")
        self._assert_transition(deal["status"], "disputed")
        updated = await self.store.update_deal(
            deal_id,
            {"status": "disputed", "dispute_reason": str(reason or "Dispute opened").strip()[:400]},
        )
        role = (
            "owner"
            if self.is_owner(actor_id)
            else ("buyer" if int(actor_id) == int(deal["buyer_id"]) else ("seller" if int(actor_id) == int(deal["seller_id"]) else "admin"))
        )
        await self._audit(
            actor_user_id=actor_id,
            actor_role=role,
            action="open_dispute",
            entity_type="deal",
            entity_id=deal_id,
            details={"reason": str(reason)[:240]},
        )
        return {"ok": True, "deal": updated}

    async def resolve_dispute_refund(
        self, *, deal_id: str, actor_id: int, reason: str = ""
    ) -> dict[str, Any]:
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if int(deal.get("assigned_admin_id") or 0) != int(actor_id) and not self.is_owner(actor_id):
            raise EscrowPermissionError("Only the assigned admin or Owner can refund a deal.")
        self._assert_transition(deal["status"], "refunded")
        updated = await self.store.update_deal(
            deal_id,
            {"status": "refunded", "dispute_reason": reason[:300] or deal.get("dispute_reason")},
        )
        await self._audit(
            actor_user_id=actor_id,
            actor_role="owner" if self.is_owner(actor_id) else "admin",
            action="refund_deal",
            entity_type="deal",
            entity_id=deal_id,
            details={"reason": reason[:200]},
        )
        return {"ok": True, "deal": updated}

    async def cancel_deal(self, *, deal_id: str, actor_id: int, reason: str = "") -> dict[str, Any]:
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if (
            int(actor_id) not in (int(deal["buyer_id"]), int(deal.get("assigned_admin_id") or 0))
            and not self.is_owner(actor_id)
        ):
            raise EscrowPermissionError("Only the buyer, assigned admin, or Owner can cancel this deal.")
        self._assert_transition(deal["status"], "cancelled")
        updated = await self.store.update_deal(deal_id, {"status": "cancelled"})
        await self._audit(
            actor_user_id=actor_id,
            actor_role="owner" if self.is_owner(actor_id) else "buyer",
            action="cancel_deal",
            entity_type="deal",
            entity_id=deal_id,
            details={"reason": reason[:200]},
        )
        return {"ok": True, "deal": updated}

    # -----------------------------------------------------------------------
    # 6. Ledger / Accounting (Per-Admin Dashboard, Owner Summary, Daily Report)
    # -----------------------------------------------------------------------

    async def get_admin_dashboard(self, *, actor_id: int, admin_id: int) -> dict[str, Any]:
        if int(actor_id) != int(admin_id) and not self.is_owner(actor_id):
            raise EscrowPermissionError("You can only view your own escrow admin dashboard.")
        adm = await self.store.get_escrow_admin(admin_id)
        if not adm:
            raise EscrowValidationError("Escrow admin not found.")
        deals = await self.store.list_deals(admin_id=admin_id, limit=500)
        completed = [d for d in deals if d.get("status") == "completed"]
        held = [d for d in deals if d.get("status") in FUNDS_HELD_STATUSES]
        active = [d for d in deals if d.get("status") in ACTIVE_DEAL_STATUSES]
        return {
            "admin_id": int(admin_id),
            "username": adm.get("username"),
            "status": adm.get("status"),
            "bkash_number": adm.get("bkash_number"),
            "nagad_number": adm.get("nagad_number"),
            "total_deals": len(deals),
            "active_deals": len(active),
            "completed_deals": len(completed),
            "disputed_deals": sum(1 for d in deals if d.get("status") == "disputed"),
            "total_volume": _money(sum(float(d.get("amount") or 0) for d in completed)),
            "fee_earned": _money(sum(float(d.get("admin_fee_share") or 0) for d in completed)),
            "funds_in_hand": _money(sum(float(d.get("amount") or 0) for d in held)),
        }

    async def get_owner_summary(self, *, owner_id: int) -> dict[str, Any]:
        """OWNER-ONLY: Full ledger summary across all escrow admins."""
        self._require_owner(owner_id, "get_owner_summary")
        admins = await self.store.list_escrow_admins(only_active=False)
        all_deals = await self.store.list_deals(limit=1000)
        per_admin: list[dict[str, Any]] = []
        for adm in admins:
            aid = int(adm["telegram_user_id"])
            per_admin.append(await self.get_admin_dashboard(actor_id=owner_id, admin_id=aid))

        completed = [d for d in all_deals if d.get("status") == "completed"]
        held = [d for d in all_deals if d.get("status") in FUNDS_HELD_STATUSES]
        return {
            "total_admins": len(admins),
            "online_admins": sum(1 for a in admins if a.get("is_active") and a.get("status") == "online"),
            "total_deals": len(all_deals),
            "completed_deals": len(completed),
            "disputed_deals": sum(1 for d in all_deals if d.get("status") == "disputed"),
            "scammer_blocked_deals": sum(1 for d in all_deals if d.get("scammer_flagged")),
            "total_volume": _money(sum(float(d.get("amount") or 0) for d in completed)),
            "total_fees": _money(sum(float(d.get("fee_amount") or 0) for d in completed)),
            "total_admin_fee_share": _money(sum(float(d.get("admin_fee_share") or 0) for d in completed)),
            "total_owner_fee_share": _money(sum(float(d.get("owner_fee_share") or 0) for d in completed)),
            "total_funds_in_hand": _money(sum(float(d.get("amount") or 0) for d in held)),
            "admins": per_admin,
        }

    async def get_daily_report(self, *, actor_id: int, date_str: str | None = None) -> dict[str, Any]:
        """Daily escrow summary for a given UTC date (YYYY-MM-DD, default today)."""
        is_adm = (await self.store.get_escrow_admin(actor_id)) is not None
        if not self.is_owner(actor_id) and not is_adm:
            raise EscrowPermissionError("Only Owner or registered Escrow Admins can view daily reports.")
        day = (date_str or _now_utc().strftime("%Y-%m-%d")).strip()
        deals = (
            await self.store.list_deals(limit=1000)
            if self.is_owner(actor_id)
            else await self.store.list_deals(admin_id=actor_id, limit=500)
        )
        day_deals = [d for d in deals if str(d.get("created_at") or "").startswith(day)]
        completed = [d for d in day_deals if d.get("status") == "completed"]
        return {
            "date": day,
            "scope": "all_admins" if self.is_owner(actor_id) else f"admin:{actor_id}",
            "deals_created": len(day_deals),
            "deals_completed": len(completed),
            "deals_disputed": sum(1 for d in day_deals if d.get("status") == "disputed"),
            "scammer_blocks": sum(1 for d in day_deals if d.get("scammer_flagged")),
            "completed_volume": _money(sum(float(d.get("amount") or 0) for d in completed)),
            "total_fees": _money(sum(float(d.get("fee_amount") or 0) for d in completed)),
            "owner_fee_share": _money(sum(float(d.get("owner_fee_share") or 0) for d in completed)),
        }
