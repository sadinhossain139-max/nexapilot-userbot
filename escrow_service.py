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
VALID_FEE_PAYERS: frozenset[str] = frozenset({"buyer", "seller", "split"})
VALID_DISPUTE_DECISIONS: frozenset[str] = frozenset({"release", "refund", "partial"})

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
        "payment_partial",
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
    "payment_submitted": frozenset({"admin_approved", "payment_partial", "awaiting_payment", "disputed", "cancelled"}),
    "payment_partial": frozenset({"payment_submitted", "admin_approved", "awaiting_payment", "disputed", "refunded", "cancelled"}),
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
DEFAULT_FEE_PERCENT = 2.0  # >1,000 BDT: 2%; <=1,000 BDT: flat 20 BDT
FLAT_FEE_THRESHOLD_BDT = 1000.0
FLAT_FEE_AMOUNT_BDT = 20.0
DEFAULT_NEW_ADMIN_DEAL_LIMIT = 5000.0
BD_WALLET_RE = re.compile(r"^(?:\+?88)?(01[3-9]\d{8})$")
TRX_ID_RE = re.compile(r"^[A-Z0-9_-]{6,32}$")
_BN_DIGIT_MAP = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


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


def calculate_escrow_fee(amount: float, *, percent_above_threshold: float = DEFAULT_FEE_PERCENT) -> float:
    """Owner-approved Phase 2 fee slab: <= 1,000 BDT -> flat 20 BDT; > 1,000 BDT -> 2%."""
    amt = _money(amount)
    if amt <= 0:
        raise EscrowValidationError("Deal amount must be greater than 0.")
    if amt <= FLAT_FEE_THRESHOLD_BDT:
        return _money(FLAT_FEE_AMOUNT_BDT)
    return _money(amt * (float(percent_above_threshold) / 100.0))


def compute_fee_breakdown(
    amount: float,
    *,
    fee_amount: float | None = None,
    fee_payer: str = "seller",
    percent_above_threshold: float = DEFAULT_FEE_PERCENT,
) -> dict[str, Any]:
    """Compute exact buyer_total_payable, seller_payout, and fee split by fee_payer (buyer|seller|split)."""
    amt = _money(amount)
    payer = str(fee_payer or "seller").strip().lower()
    if payer not in VALID_FEE_PAYERS:
        raise EscrowValidationError("fee_payer must be 'buyer', 'seller', or 'split'.")
    fee = _money(fee_amount) if fee_amount is not None else calculate_escrow_fee(amt, percent_above_threshold=percent_above_threshold)
    if fee < 0:
        raise EscrowValidationError("Fee cannot be negative.")

    if payer == "buyer":
        buyer_fee = fee
        seller_fee = 0.0
    elif payer == "split":
        buyer_fee = _money(fee / 2.0)
        seller_fee = _money(fee - buyer_fee)
    else:  # seller
        buyer_fee = 0.0
        seller_fee = fee

    buyer_total_payable = _money(amt + buyer_fee)
    seller_payout = _money(amt - seller_fee)
    if seller_payout <= 0:
        raise EscrowValidationError("Deal amount must be greater than the seller's share of the fee.")

    return {
        "amount": amt,
        "fee_amount": fee,
        "fee_payer": payer,
        "buyer_fee_amount": buyer_fee,
        "seller_fee_amount": seller_fee,
        "buyer_total_payable": buyer_total_payable,
        "seller_payout": seller_payout,
    }


def calculate_progressive_admin_limit(completed_deals: int) -> float:
    """New escrow admins start with a small deal cap that grows automatically with completed deals."""
    c = max(0, int(completed_deals))
    if c >= 25:
        return 100000.0
    if c >= 10:
        return 50000.0
    if c >= 3:
        return 15000.0
    return DEFAULT_NEW_ADMIN_DEAL_LIMIT


def parse_bd_payment_sms(raw_text: str) -> dict[str, Any]:
    """
    Extract method (bkash/nagad), amount, and TrxID from a forwarded BD payment SMS/notification.
    Used ONLY for suggestion matching — NEVER triggers auto-approval.
    """
    txt = str(raw_text or "").translate(_BN_DIGIT_MAP).strip()
    low = txt.lower()
    method: str | None = None
    if "bkash" in low or "বিকাশ" in low:
        method = "bkash"
    elif "nagad" in low or "নগদ" in low:
        method = "nagad"

    trx_id: str | None = None
    m_trx = re.search(
        r"(?:trx\s*id|txnid|txn\s*id|transaction\s*id|ট্রানজেকশন\s*আইডি)\s*[:#\-]?\s*([A-Za-z0-9_-]{6,32})",
        txt,
        flags=re.IGNORECASE,
    )
    if m_trx:
        trx_id = m_trx.group(1).strip().upper()
    else:
        # Fallback: standalone alphanumeric token containing both letters and digits (8-16 chars)
        for tok in re.findall(r"\b[A-Za-z0-9]{8,16}\b", txt):
            if any(c.isalpha() for c in tok) and any(c.isdigit() for c in tok):
                trx_id = tok.upper()
                break

    amount: float | None = None
    m_amt = re.search(
        r"(?:tk\.?|bdt|টাকা|amount\s*[:\-]?|received\s+tk\.?)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
        txt,
        flags=re.IGNORECASE,
    )
    if not m_amt:
        m_amt = re.search(
            r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:tk\.?|bdt|টাকা)",
            txt,
            flags=re.IGNORECASE,
        )
    if m_amt:
        try:
            amount = _money(m_amt.group(1).replace(",", ""))
        except Exception:
            amount = None

    return {"method": method, "amount": amount, "trx_id": trx_id}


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


def mask_bd_wallet(raw: str | None) -> str | None:
    """Mask a BD mobile wallet number for public group display, showing ONLY the last 3 digits (e.g. ********111)."""
    if raw is None or not str(raw).strip():
        return None
    digits = re.sub(r"\D+", "", str(raw).strip())
    if len(digits) <= 3:
        return "*" * len(digits)
    return ("*" * (len(digits) - 3)) + digits[-3:]


def format_user_mention(
    user_id: int | None,
    username: str | None = None,
    display_name: str | None = None,
) -> str:
    """Format a safe group mention/tag for buyer, seller, or admin."""
    uname = str(username or "").strip().lstrip("@")
    if uname:
        return f"@{uname}"
    name = str(display_name or "").strip()
    if name and user_id is not None:
        return f"{name} (ID: {int(user_id)})"
    if user_id is not None:
        return f"User {int(user_id)}"
    return "Unknown"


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
        max_deal_amount: float | None = None,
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

        existing = await self.store.get_escrow_admin(telegram_user_id)
        completed_cnt = int((existing or {}).get("completed_deals_count") or 0)
        resolved_limit = (
            _money(max(1.0, float(max_deal_amount)))
            if max_deal_amount is not None
            else calculate_progressive_admin_limit(completed_cnt)
        )

        row = await self.store.upsert_escrow_admin(
            {
                "telegram_user_id": int(telegram_user_id),
                "username": (username or "").strip().lstrip("@") or None,
                "display_name": (display_name or "").strip() or None,
                "bkash_number": bkash,
                "nagad_number": nagad,
                "status": st,
                "max_active_deals": max(1, int(max_active_deals)),
                "max_deal_amount": resolved_limit,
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
        fee_payer: str = "seller",
        preferred_admin_id: int | None = None,
        buyer_wallet: str | None = None,
        seller_wallet: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a new escrow deal:
        1. Applies Phase 2 fee slab (<=1,000 BDT flat 20 BDT; >1,000 BDT 2%) and fee_payer (buyer|seller|split).
        2. Screens BOTH buyer & seller against scammer_registry first; if matched, halts deal & returns scammer_alert=True.
        3. Selects online admin (manual pick OR round-robin) and transitions created -> admin_assigned with 5m timeout.
        4. Attaches party_trust (trust score + past ratings) so both parties see reputation up front.
        """
        if group_chat_id is None or int(group_chat_id) >= 0:
            raise EscrowValidationError(
                "Escrow deals happen in the Telegram group ONLY — cannot create a deal in bot DM/inbox. Please go to the group."
            )
        if int(buyer_id) == int(seller_id):
            raise EscrowValidationError("Buyer and seller cannot be the same user.")
        amt = _money(amount)
        if amt <= 0:
            raise EscrowValidationError("Deal amount must be greater than 0.")
        desc = str(item_description or "").strip()[:400]
        if not desc:
            raise EscrowValidationError("Item description cannot be empty.")

        breakdown = compute_fee_breakdown(
            amt,
            fee_amount=fee_amount,
            fee_payer=fee_payer,
            percent_above_threshold=self.default_fee_percent,
        )
        fee = breakdown["fee_amount"]
        seller_payout = breakdown["seller_payout"]
        buyer_total_payable = breakdown["buyer_total_payable"]
        buyer_fee_amount = breakdown["buyer_fee_amount"]
        seller_fee_amount = breakdown["seller_fee_amount"]
        norm_fee_payer = breakdown["fee_payer"]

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
                    "fee_payer": norm_fee_payer,
                    "buyer_fee_amount": buyer_fee_amount,
                    "seller_fee_amount": seller_fee_amount,
                    "buyer_total_payable": buyer_total_payable,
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
            amount=buyer_total_payable,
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
                "fee_payer": norm_fee_payer,
                "buyer_fee_amount": buyer_fee_amount,
                "seller_fee_amount": seller_fee_amount,
                "buyer_total_payable": buyer_total_payable,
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
            details={
                "amount": amt,
                "fee": fee,
                "fee_payer": norm_fee_payer,
                "buyer_total_payable": buyer_total_payable,
                "seller_payout": seller_payout,
                "assigned_admin_id": admin_uid,
            },
        )
        party_trust = {
            "buyer": await self.get_user_trust_profile(buyer_id),
            "seller": await self.get_user_trust_profile(seller_id),
            "assigned_admin": await self.get_user_trust_profile(admin_uid),
        }
        return {
            "ok": True,
            "scammer_alert": False,
            "deal": deal,
            "assigned_admin": chosen,
            "fee_breakdown": breakdown,
            "party_trust": party_trust,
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
        gid = int(deal["group_chat_id"]) if deal.get("group_chat_id") is not None else None
        if accept:
            self._assert_transition(deal["status"], "awaiting_payment")
            show_full = False
            if gid is not None and hasattr(self.store, "get_group_settings"):
                try:
                    gs = await self.store.get_group_settings(gid)
                    show_full = bool((gs or {}).get("show_full_wallet_in_group", False))
                except Exception:
                    show_full = False

            wallets = {
                "bkash": adm.get("bkash_number") if adm else None,
                "nagad": adm.get("nagad_number") if adm else None,
            }
            bkash_disp = wallets["bkash"] if show_full else mask_bd_wallet(wallets["bkash"])
            nagad_disp = wallets["nagad"] if show_full else mask_bd_wallet(wallets["nagad"])
            wallet_summary = " / ".join(
                f"{k.upper()}: {v}"
                for k, v in (("bkash", bkash_disp), ("nagad", nagad_disp))
                if v
            )
            admin_name = (
                (adm.get("display_name") or adm.get("username") or str(admin_id))
                if adm
                else str(admin_id)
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
                details={"wallet_shown": wallet_summary, "wallet_masked": not show_full, "group_chat_id": gid},
            )
            payable = float(deal.get("buyer_total_payable") or deal["amount"])
            return {
                "ok": True,
                "action": "accepted",
                "deal": updated,
                "notify_group_chat_id": gid,
                "payment_instructions": {
                    "deal_id": deal["id"],
                    "group_chat_id": gid,
                    "admin_id": int(admin_id),
                    "admin_name": admin_name,
                    "admin_username": adm.get("username") if adm else None,
                    "amount": float(deal["amount"]),
                    "fee_amount": float(deal.get("fee_amount") or 0),
                    "fee_payer": deal.get("fee_payer") or "seller",
                    "buyer_total_payable": payable,
                    "seller_payout": float(deal.get("seller_payout") or deal["amount"]),
                    "bkash_number": wallets["bkash"],
                    "nagad_number": wallets["nagad"],
                    "bkash_display": bkash_disp,
                    "nagad_display": nagad_disp,
                    "wallet_masked": not show_full,
                    "reference": deal["id"],
                    "warning": "Send ONLY to this assigned admin's wallet and put the Deal ID in Reference. Post your exact TrxID in this group (no screenshots, NEVER share PIN/password/OTP).",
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
        self,
        *,
        deal_id: str,
        admin_id: int,
        approve: bool,
        reason: str = "",
        received_amount: float | None = None,
        confirm_overpayment: bool = False,
    ) -> dict[str, Any]:
        """
        ONLY the assigned admin can Approve (money received) or Reject the buyer's TrxID.
        Phase 2: If received_amount is provided and does not match buyer_total_payable:
          - received < expected -> marks deal 'payment_partial' with shortfall warning (does NOT approve).
          - received > expected -> returns overpayment warning unless confirm_overpayment=True.
        """
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if int(deal.get("assigned_admin_id") or 0) != int(admin_id):
            raise EscrowPermissionError("Only the assigned escrow admin can approve or reject this payment.")

        expected = _money(deal.get("buyer_total_payable") or deal["amount"])

        if approve:
            if received_amount is not None:
                rec = _money(received_amount)
                if rec <= 0:
                    raise EscrowValidationError("received_amount must be greater than 0.")
                if rec < expected - 0.01:
                    self._assert_transition(deal["status"], "payment_partial")
                    shortfall = _money(expected - rec)
                    updated = await self.store.update_deal(
                        deal_id,
                        {
                            "status": "payment_partial",
                            "received_amount": rec,
                            "payment_status_note": f"partial:shortfall={shortfall}",
                        },
                    )
                    await self._audit(
                        actor_user_id=admin_id,
                        actor_role="admin",
                        action="payment_partial_mismatch",
                        entity_type="deal",
                        entity_id=deal_id,
                        details={"expected": expected, "received": rec, "shortfall": shortfall},
                    )
                    return {
                        "ok": False,
                        "action": "partial_mismatch",
                        "amount_mismatch": True,
                        "expected_amount": expected,
                        "received_amount": rec,
                        "shortfall": shortfall,
                        "deal": updated,
                        "notify_buyer_id": int(deal["buyer_id"]),
                        "warning": f"Partial payment detected! Expected {expected:.2f} BDT, received {rec:.2f} BDT (shortfall {shortfall:.2f} BDT). Deal marked 'payment_partial'.",
                    }
                if rec > expected + 0.01 and not confirm_overpayment:
                    excess = _money(rec - expected)
                    await self._audit(
                        actor_user_id=admin_id,
                        actor_role="admin",
                        action="payment_overpaid_warning",
                        entity_type="deal",
                        entity_id=deal_id,
                        details={"expected": expected, "received": rec, "excess": excess},
                    )
                    return {
                        "ok": False,
                        "action": "overpaid_warning",
                        "amount_mismatch": True,
                        "expected_amount": expected,
                        "received_amount": rec,
                        "excess": excess,
                        "deal": deal,
                        "warning": f"Overpayment detected! Expected {expected:.2f} BDT, received {rec:.2f} BDT (+{excess:.2f} BDT). Confirm explicitly if intended.",
                    }

            self._assert_transition(deal["status"], "admin_approved")
            actual_received = _money(received_amount) if received_amount is not None else expected
            note = "exact" if abs(actual_received - expected) <= 0.01 else f"overpaid:+{_money(actual_received - expected)}"
            updated = await self.store.update_deal(
                deal_id,
                {
                    "status": "admin_approved",
                    "admin_approved_at": _now_utc().isoformat(),
                    "received_amount": actual_received,
                    "payment_status_note": note,
                },
            )
            await self._audit(
                actor_user_id=admin_id,
                actor_role="admin",
                action="admin_approve_payment",
                entity_type="deal",
                entity_id=deal_id,
                details={
                    "expected": expected,
                    "received": actual_received,
                    "trx_id": deal.get("payment_trx_id"),
                },
            )
            return {
                "ok": True,
                "action": "approved",
                "amount_mismatch": False,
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
                "received_amount": None,
                "payment_status_note": None,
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
        # Phase 2: Auto-update admin completed count, trust score & progressive deal limit
        await self._refresh_admin_trust_and_limit(admin_id)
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
        if deal.get("assigned_admin_id"):
            await self._refresh_admin_trust_and_limit(int(deal["assigned_admin_id"]))
        await self._audit(
            actor_user_id=actor_id,
            actor_role=role,
            action="open_dispute",
            entity_type="deal",
            entity_id=deal_id,
            details={"reason": str(reason)[:240]},
        )
        return {"ok": True, "deal": updated}

    async def cast_dispute_vote(
        self,
        *,
        deal_id: str,
        voter_id: int,
        decision: str,
        reason: str,
        partial_buyer_amount: float | None = None,
        partial_seller_amount: float | None = None,
    ) -> dict[str, Any]:
        """
        Phase 2 Dispute Governance:
        - The admin holding funds (assigned_admin_id) CANNOT vote or decide alone.
        - Owner decision resolves immediately.
        - Otherwise, 2 independent registered admins agreeing on the same decision resolves the dispute.
        - Supports 'release', 'refund', or 'partial' with mandatory reason logged in audit trail.
        """
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if deal.get("status") != "disputed":
            raise EscrowValidationError(f"Deal {deal_id} is not in disputed status (status={deal.get('status')}).")

        dec = str(decision or "").strip().lower()
        if dec not in VALID_DISPUTE_DECISIONS:
            raise EscrowValidationError("decision must be 'release', 'refund', or 'partial'.")
        clean_reason = str(reason or "").strip()[:400]
        if not clean_reason:
            raise EscrowValidationError("A clear reason is required for every dispute vote.")

        holding_admin_id = int(deal.get("assigned_admin_id") or 0)
        is_owner = self.is_owner(voter_id)

        if not is_owner:
            if holding_admin_id and int(voter_id) == holding_admin_id:
                raise EscrowPermissionError(
                    "Conflict of interest: the admin holding funds cannot vote or decide on their own disputed deal."
                )
            adm = await self.store.get_escrow_admin(voter_id)
            if not adm or not adm.get("is_active", True):
                raise EscrowPermissionError("Only the Owner or another active Escrow Admin can vote on disputes.")

        buyer_ref: float | None = None
        seller_pay: float | None = None
        if dec == "partial":
            if partial_buyer_amount is None or partial_seller_amount is None:
                raise EscrowValidationError("Partial resolution requires both partial_buyer_amount and partial_seller_amount.")
            buyer_ref = _money(partial_buyer_amount)
            seller_pay = _money(partial_seller_amount)
            max_pool = _money(deal.get("received_amount") or deal.get("buyer_total_payable") or deal["amount"])
            if buyer_ref < 0 or seller_pay < 0 or _money(buyer_ref + seller_pay) > max_pool + 0.01:
                raise EscrowValidationError(
                    f"Partial amounts ({buyer_ref} + {seller_pay}) cannot exceed held amount ({max_pool})."
                )

        vote_row = await self.store.create_dispute_vote(
            {
                "deal_id": deal["id"],
                "voter_id": int(voter_id),
                "voter_role": "owner" if is_owner else "admin",
                "decision": dec,
                "partial_buyer_amount": buyer_ref,
                "partial_seller_amount": seller_pay,
                "reason": clean_reason,
            }
        )
        await self._audit(
            actor_user_id=voter_id,
            actor_role="owner" if is_owner else "admin",
            action="cast_dispute_vote",
            entity_type="deal",
            entity_id=deal["id"],
            details={
                "decision": dec,
                "reason": clean_reason,
                "partial_buyer_amount": buyer_ref,
                "partial_seller_amount": seller_pay,
            },
        )

        votes = await self.store.list_dispute_votes(deal["id"])
        matching_admin_votes = [
            v for v in votes if v.get("voter_role") == "admin" and v.get("decision") == dec
        ]

        resolved = is_owner or len(matching_admin_votes) >= 2
        if not resolved:
            return {
                "ok": True,
                "resolved": False,
                "vote": vote_row,
                "votes_for_decision": len(matching_admin_votes),
                "votes_needed": 2,
                "deal": deal,
            }

        target_status = "refunded" if dec == "refund" else "completed"
        self._assert_transition(deal["status"], target_status)
        voters_used = [int(voter_id)] if is_owner else [int(v["voter_id"]) for v in matching_admin_votes[:2]]
        if dec == "refund":
            buyer_ref = _money(deal.get("received_amount") or deal.get("buyer_total_payable") or deal["amount"])
            seller_pay = 0.0
        elif dec == "release":
            buyer_ref = 0.0
            seller_pay = _money(deal.get("seller_payout") or deal["amount"])

        now_iso = _now_utc().isoformat()
        updates: dict[str, Any] = {
            "status": target_status,
            "dispute_resolution": dec,
            "dispute_buyer_refund": buyer_ref,
            "dispute_seller_payout": seller_pay,
            "dispute_resolved_by": {
                "method": "owner_override" if is_owner else "two_admin_vote",
                "voters": voters_used,
                "reason": clean_reason,
                "resolved_at": now_iso,
            },
        }
        if target_status == "completed":
            updates["completed_at"] = now_iso
        updated = await self.store.update_deal(deal["id"], updates)
        if holding_admin_id:
            await self._refresh_admin_trust_and_limit(holding_admin_id)
        await self._audit(
            actor_user_id=voter_id,
            actor_role="owner" if is_owner else "admin",
            action=f"dispute_resolved_{dec}",
            entity_type="deal",
            entity_id=deal["id"],
            details={
                "decision": dec,
                "voters": voters_used,
                "buyer_refund": buyer_ref,
                "seller_payout": seller_pay,
                "reason": clean_reason,
            },
        )
        return {
            "ok": True,
            "resolved": True,
            "decision": dec,
            "voters": voters_used,
            "vote": vote_row,
            "deal": updated,
        }

    async def resolve_dispute_refund(
        self, *, deal_id: str, actor_id: int, reason: str = ""
    ) -> dict[str, Any]:
        """Direct refund: for disputed deals, Owner-only (holding admin cannot decide alone)."""
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if deal.get("status") == "disputed":
            if not self.is_owner(actor_id):
                raise EscrowPermissionError(
                    "Disputed deals require Owner decision or 2 independent admin votes via cast_dispute_vote."
                )
        elif int(deal.get("assigned_admin_id") or 0) != int(actor_id) and not self.is_owner(actor_id):
            raise EscrowPermissionError("Only the assigned admin or Owner can refund a deal.")
        self._assert_transition(deal["status"], "refunded")
        updated = await self.store.update_deal(
            deal_id,
            {
                "status": "refunded",
                "dispute_resolution": "refund",
                "dispute_reason": reason[:300] or deal.get("dispute_reason"),
            },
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
    # 7. Trust Score, Progressive Admin Limits & Post-Deal Ratings
    # -----------------------------------------------------------------------

    async def get_user_trust_profile(self, user_id: int) -> dict[str, Any]:
        """Compute live Trust Score (0-100) for any Buyer, Seller, or Escrow Admin from deals + ratings."""
        uid = int(user_id)
        user_deals = await self.store.list_deals(user_id=uid, limit=500)
        admin_deals = await self.store.list_deals(admin_id=uid, limit=500)
        seen: dict[str, dict[str, Any]] = {}
        for d in user_deals + admin_deals:
            seen[str(d["id"])] = d
        all_deals = list(seen.values())

        completed_cnt = sum(1 for d in all_deals if d.get("status") == "completed")
        disputed_cnt = sum(
            1 for d in all_deals if d.get("status") == "disputed" or bool(d.get("dispute_reason"))
        )
        ratings = await self.store.list_ratings_for_user(uid, limit=50)
        ratings_cnt = len(ratings)
        avg_rating = round(sum(int(r.get("stars") or 0) for r in ratings) / ratings_cnt, 2) if ratings_cnt else 0.0

        score = 50.0 + min(35.0, completed_cnt * 4.0) - (disputed_cnt * 12.0)
        if ratings_cnt > 0:
            score += (avg_rating - 3.0) * 7.5
        score = round(max(0.0, min(100.0, score)), 2)

        if score < 35.0:
            tier = "high_risk"
        elif completed_cnt >= 10 and score >= 75.0:
            tier = "verified"
        elif completed_cnt >= 3 and score >= 60.0:
            tier = "trusted"
        else:
            tier = "new"

        return {
            "user_id": uid,
            "trust_score": score,
            "tier": tier,
            "completed_deals": completed_cnt,
            "disputed_deals": disputed_cnt,
            "avg_rating": avg_rating,
            "ratings_count": ratings_cnt,
            "recent_ratings": [
                {
                    "deal_id": r.get("deal_id"),
                    "stars": int(r.get("stars") or 0),
                    "comment": r.get("comment") or "",
                    "rater_role": r.get("rater_role"),
                }
                for r in ratings[:3]
            ],
        }

    async def _refresh_admin_trust_and_limit(self, admin_id: int) -> dict[str, Any] | None:
        adm = await self.store.get_escrow_admin(admin_id)
        if not adm:
            return None
        profile = await self.get_user_trust_profile(admin_id)
        admin_deals = await self.store.list_deals(admin_id=admin_id, limit=500)
        completed_cnt = sum(1 for d in admin_deals if d.get("status") == "completed")
        disputed_cnt = sum(
            1 for d in admin_deals if d.get("status") == "disputed" or bool(d.get("dispute_reason"))
        )
        progressive_cap = calculate_progressive_admin_limit(completed_cnt)
        current_cap = float(adm.get("max_deal_amount") or DEFAULT_NEW_ADMIN_DEAL_LIMIT)
        new_cap = max(current_cap, progressive_cap)
        return await self.store.update_escrow_admin(
            admin_id,
            {
                "completed_deals_count": completed_cnt,
                "disputed_deals_count": disputed_cnt,
                "trust_score": profile["trust_score"],
                "avg_rating": profile["avg_rating"],
                "ratings_count": profile["ratings_count"],
                "max_deal_amount": _money(new_cap),
            },
        )

    async def submit_deal_rating(
        self,
        *,
        deal_id: str,
        rater_id: int,
        target_user_id: int,
        stars: int,
        comment: str = "",
    ) -> dict[str, Any]:
        """Buyer or Seller submits a 1-5 star rating + comment after a completed/refunded deal."""
        deal = await self.store.get_deal(deal_id)
        if not deal:
            raise EscrowValidationError(f"Deal {deal_id} not found.")
        if deal.get("status") not in ("completed", "refunded"):
            raise EscrowValidationError("Ratings can only be submitted after a deal is completed or refunded.")

        rid = int(rater_id)
        tid = int(target_user_id)
        buyer_id = int(deal["buyer_id"])
        seller_id = int(deal["seller_id"])
        admin_id = int(deal.get("assigned_admin_id") or 0)

        if rid == buyer_id:
            rater_role = "buyer"
        elif rid == seller_id:
            rater_role = "seller"
        else:
            raise EscrowPermissionError("Only the deal buyer or seller can submit a rating.")

        if rid == tid:
            raise EscrowValidationError("You cannot rate yourself.")
        if tid == buyer_id:
            target_role = "buyer"
        elif tid == seller_id:
            target_role = "seller"
        elif admin_id and tid == admin_id:
            target_role = "admin"
        else:
            raise EscrowValidationError("You can only rate the counterparty or the assigned escrow admin.")

        s_val = int(stars)
        if not (1 <= s_val <= 5):
            raise EscrowValidationError("Rating stars must be between 1 and 5.")

        existing = await self.store.list_ratings_for_deal(deal["id"])
        if any(int(r["rater_id"]) == rid and int(r["target_user_id"]) == tid for r in existing):
            raise EscrowValidationError("You have already rated this user for this deal.")

        row = await self.store.create_rating(
            {
                "deal_id": deal["id"],
                "rater_id": rid,
                "rater_role": rater_role,
                "target_user_id": tid,
                "target_role": target_role,
                "stars": s_val,
                "comment": str(comment or "").strip()[:300] or None,
            }
        )
        if target_role == "admin":
            await self._refresh_admin_trust_and_limit(tid)
        trust = await self.get_user_trust_profile(tid)
        await self._audit(
            actor_user_id=rid,
            actor_role=rater_role,
            action="submit_deal_rating",
            entity_type="deal",
            entity_id=deal["id"],
            details={"target_user_id": tid, "target_role": target_role, "stars": s_val},
        )
        return {"ok": True, "rating": row, "target_trust": trust}

    # -----------------------------------------------------------------------
    # 8. Forwarded SMS / Notification Payment Auto-Match Suggestion (NO Auto-Approve)
    # -----------------------------------------------------------------------

    async def suggest_payment_match_from_sms(
        self, *, admin_id: int, raw_text: str
    ) -> dict[str, Any]:
        """
        Admin forwards bKash/Nagad SMS or notification text.
        NexaPilot extracts TrxID + amount and matches against this admin's pending deals.
        NEVER auto-approves — returns a suggestion so the admin presses Approve manually.
        """
        adm = await self.store.get_escrow_admin(admin_id)
        if not adm and not self.is_owner(admin_id):
            raise EscrowPermissionError("Only registered Escrow Admins or the Owner can use SMS payment matching.")

        parsed = parse_bd_payment_sms(raw_text)
        trx = parsed["trx_id"]
        amt = parsed["amount"]
        method = parsed["method"]

        deals = (
            await self.store.list_deals(limit=200)
            if self.is_owner(admin_id) and not adm
            else await self.store.list_deals(admin_id=admin_id, limit=200)
        )
        pending = [
            d for d in deals if d.get("status") in ("awaiting_payment", "payment_submitted", "payment_partial")
        ]

        matched_deal: dict[str, Any] | None = None
        match_status = "no_match"
        amount_matches = False

        # Priority 1: Exact TrxID match on a pending deal
        if trx:
            for d in pending:
                if str(d.get("payment_trx_id") or "").upper() == trx:
                    matched_deal = d
                    expected = _money(d.get("buyer_total_payable") or d["amount"])
                    if amt is not None and abs(amt - expected) <= 0.01:
                        match_status = "exact_match"
                        amount_matches = True
                    elif amt is not None:
                        match_status = "amount_mismatch"
                        amount_matches = False
                    else:
                        match_status = "trx_match"
                    break

        # Priority 2: Unique exact amount match on awaiting_payment/payment_submitted deals
        if matched_deal is None and amt is not None:
            amt_hits = [
                d for d in pending if abs(_money(d.get("buyer_total_payable") or d["amount"]) - amt) <= 0.01
            ]
            if len(amt_hits) == 1:
                matched_deal = amt_hits[0]
                match_status = "amount_match_suggested"
                amount_matches = True

        rec = await self.store.create_payment_match(
            {
                "admin_id": int(admin_id),
                "raw_text": str(raw_text or "").strip()[:800],
                "extracted_trx_id": trx,
                "extracted_amount": amt,
                "extracted_method": method,
                "matched_deal_id": matched_deal["id"] if matched_deal else None,
                "match_status": match_status,
            }
        )
        await self._audit(
            actor_user_id=admin_id,
            actor_role="owner" if self.is_owner(admin_id) else "admin",
            action="sms_payment_match_suggested",
            entity_type="payment_match",
            entity_id=str(matched_deal["id"]) if matched_deal else str(rec.get("id")),
            details={
                "trx_id": trx,
                "amount": amt,
                "method": method,
                "match_status": match_status,
                "auto_approved": False,
            },
        )
        return {
            "ok": True,
            "extracted": parsed,
            "matched_deal": matched_deal,
            "match_status": match_status,
            "amount_matches": amount_matches,
            "requires_manual_approval": True,
            "record": rec,
        }

    # -----------------------------------------------------------------------
    # 9. Ledger / Accounting (Per-Admin Dashboard, Owner Summary, Daily Report)
    # -----------------------------------------------------------------------

    async def get_admin_dashboard(self, *, actor_id: int, admin_id: int) -> dict[str, Any]:
        if int(actor_id) != int(admin_id) and not self.is_owner(actor_id):
            raise EscrowPermissionError("You can only view your own escrow admin dashboard.")
        adm = await self.store.get_escrow_admin(admin_id)
        if not adm:
            raise EscrowValidationError("Escrow admin not found.")
        deals = await self.store.list_deals(admin_id=admin_id, limit=500)
        today_str = _now_utc().strftime("%Y-%m-%d")
        completed = [d for d in deals if d.get("status") == "completed"]
        held = [d for d in deals if d.get("status") in FUNDS_HELD_STATUSES]
        active = [d for d in deals if d.get("status") in ACTIVE_DEAL_STATUSES]
        today_deals = [d for d in deals if str(d.get("created_at") or "").startswith(today_str)]
        today_completed = [d for d in completed if str(d.get("completed_at") or d.get("created_at") or "").startswith(today_str)]
        trust = await self.get_user_trust_profile(admin_id)
        return {
            "admin_id": int(admin_id),
            "username": adm.get("username"),
            "display_name": adm.get("display_name"),
            "status": adm.get("status"),
            "bkash_number": adm.get("bkash_number"),
            "nagad_number": adm.get("nagad_number"),
            "max_deal_amount": float(adm.get("max_deal_amount") or DEFAULT_NEW_ADMIN_DEAL_LIMIT),
            "trust_score": trust["trust_score"],
            "trust_tier": trust["tier"],
            "avg_rating": trust["avg_rating"],
            "ratings_count": trust["ratings_count"],
            "total_deals": len(deals),
            "today_deals": len(today_deals),
            "active_deals": len(active),
            "pending_deals": len(active),
            "pending_deals_list": [
                {
                    "id": d["id"],
                    "status": d.get("status"),
                    "amount": float(d.get("amount") or 0),
                    "buyer_total_payable": float(d.get("buyer_total_payable") or d.get("amount") or 0),
                    "fee_amount": float(d.get("fee_amount") or 0),
                    "fee_payer": d.get("fee_payer") or "seller",
                    "item_description": d.get("item_description"),
                    "payment_trx_id": d.get("payment_trx_id"),
                    "created_at": d.get("created_at"),
                }
                for d in active[:25]
            ],
            "completed_deals": len(completed),
            "disputed_deals": sum(1 for d in deals if d.get("status") == "disputed"),
            "total_volume": _money(sum(float(d.get("amount") or 0) for d in completed)),
            "fee_earned": _money(sum(float(d.get("admin_fee_share") or 0) for d in completed)),
            "today_fee_earned": _money(sum(float(d.get("admin_fee_share") or 0) for d in today_completed)),
            "funds_in_hand": _money(
                sum(float(d.get("received_amount") or d.get("buyer_total_payable") or d.get("amount") or 0) for d in held)
            ),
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
        active = [d for d in all_deals if d.get("status") in ACTIVE_DEAL_STATUSES]
        today_report = await self.get_daily_report(actor_id=owner_id)
        return {
            "total_admins": len(admins),
            "online_admins": sum(1 for a in admins if a.get("is_active") and a.get("status") == "online"),
            "total_deals": len(all_deals),
            "pending_deals": len(active),
            "completed_deals": len(completed),
            "disputed_deals": sum(1 for d in all_deals if d.get("status") == "disputed"),
            "scammer_blocked_deals": sum(1 for d in all_deals if d.get("scammer_flagged")),
            "total_volume": _money(sum(float(d.get("amount") or 0) for d in completed)),
            "total_fees": _money(sum(float(d.get("fee_amount") or 0) for d in completed)),
            "total_admin_fee_share": _money(sum(float(d.get("admin_fee_share") or 0) for d in completed)),
            "total_owner_fee_share": _money(sum(float(d.get("owner_fee_share") or 0) for d in completed)),
            "total_funds_in_hand": _money(
                sum(float(d.get("received_amount") or d.get("buyer_total_payable") or d.get("amount") or 0) for d in held)
            ),
            "daily_report": today_report,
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
            "admin_fee_share": _money(sum(float(d.get("admin_fee_share") or 0) for d in completed)),
            "owner_fee_share": _money(sum(float(d.get("owner_fee_share") or 0) for d in completed)),
        }

