from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from escrow_service import EscrowPermissionError, EscrowValidationError
from webapp_api import get_verified_user

logger = logging.getLogger("nexapilot.escrow_api")

router = APIRouter(prefix="/api/webapp/escrow", tags=["NexaPilot Escrow & Moderation"])

_escrow_runtime: dict[str, Any] = {
    "escrow_service": None,
    "moderation_service": None,
}


def configure_escrow_runtime(*, escrow_service: Any, moderation_service: Any) -> None:
    _escrow_runtime["escrow_service"] = escrow_service
    _escrow_runtime["moderation_service"] = moderation_service


def _get_services() -> tuple[Any, Any]:
    esc = _escrow_runtime.get("escrow_service")
    mod = _escrow_runtime.get("moderation_service")
    if esc is None or mod is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Escrow & Group Management services are initializing.",
        )
    return esc, mod


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, EscrowPermissionError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if isinstance(exc, EscrowValidationError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


# -- Request Models (NEVER accept wallet passwords or PINs) --


class RegisterAdminReq(BaseModel):
    telegram_user_id: int
    username: str | None = None
    display_name: str | None = None
    bkash_number: str | None = None
    nagad_number: str | None = None
    max_active_deals: int = Field(5, ge=1, le=50)
    max_deal_amount: float = Field(100000.0, gt=0)
    fee_share_percent: float = Field(50.0, ge=0, le=100)
    status: str = Field("offline")


class AdminStatusReq(BaseModel):
    status: str


class WalletChangeReq(BaseModel):
    bkash_number: str | None = None
    nagad_number: str | None = None


class CreateDealReq(BaseModel):
    group_chat_id: int | None = None
    seller_id: int
    seller_username: str | None = None
    item_description: str = Field(..., min_length=2, max_length=400)
    amount: float = Field(..., gt=0)
    fee_amount: float | None = Field(None, ge=0)
    preferred_admin_id: int | None = None
    buyer_wallet: str | None = None
    seller_wallet: str | None = None


class SubmitPaymentReq(BaseModel):
    payment_method: str
    trx_id: str | None = None
    has_screenshot_only: bool = False


class ReviewPaymentReq(BaseModel):
    approve: bool
    reason: str = ""


class ReleaseFundsReq(BaseModel):
    release_trx_id: str = Field(..., min_length=6, max_length=32)


class DisputeReq(BaseModel):
    reason: str = Field(..., min_length=2, max_length=400)


class ScammerAddReq(BaseModel):
    telegram_user_id: int | None = None
    usernames: list[str] = Field(default_factory=list)
    wallet_numbers: list[str] = Field(default_factory=list)
    scam_pattern: str = ""
    evidence: str = ""


class WarnReq(BaseModel):
    group_chat_id: int
    target_user_id: int
    target_username: str | None = None
    reason: str = Field(..., min_length=2, max_length=300)
    expiry_days: int = Field(30, ge=1, le=365)


class BanReq(BaseModel):
    group_chat_id: int
    target_user_id: int
    target_username: str | None = None
    reason: str = Field(..., min_length=2, max_length=300)
    evidence: str = ""


# -- Admin Registry Endpoints --


@router.get("/admins/online")
async def api_list_online_admins(
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    admins = await esc.list_online_admins()
    # Public listing returns status/name/limits (wallet is only shown after deal assignment!)
    safe_list = [
        {
            "telegram_user_id": a["telegram_user_id"],
            "username": a.get("username"),
            "display_name": a.get("display_name"),
            "status": a.get("status"),
            "max_deal_amount": a.get("max_deal_amount"),
            "has_bkash": bool(a.get("bkash_number")),
            "has_nagad": bool(a.get("nagad_number")),
        }
        for a in admins
    ]
    return {"admins": safe_list}


@router.post("/admins")
async def api_register_admin(
    payload: RegisterAdminReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        row = await esc.register_admin(owner_id=user["owner_user_id"], **payload.model_dump())
        return {"ok": True, "admin": row}
    except Exception as exc:
        _raise_http(exc)


@router.post("/admins/{admin_id}/status")
async def api_set_admin_status(
    admin_id: int,
    payload: AdminStatusReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        row = await esc.set_admin_status(
            actor_id=user["owner_user_id"], admin_id=admin_id, status=payload.status
        )
        return {"ok": True, "admin": row}
    except Exception as exc:
        _raise_http(exc)


@router.post("/admins/wallet-change-request")
async def api_request_wallet_change(
    payload: WalletChangeReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        row = await esc.request_wallet_change(
            admin_id=user["owner_user_id"],
            bkash_number=payload.bkash_number,
            nagad_number=payload.nagad_number,
        )
        return {"ok": True, "admin": row}
    except Exception as exc:
        _raise_http(exc)


@router.post("/admins/{admin_id}/wallet-change-review")
async def api_review_wallet_change(
    admin_id: int,
    approve: bool = Query(...),
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        row = await esc.review_wallet_change(
            owner_id=user["owner_user_id"], admin_id=admin_id, approve=approve
        )
        return {"ok": True, "admin": row}
    except Exception as exc:
        _raise_http(exc)


# -- Deal Lifecycle Endpoints --


@router.post("/deals")
async def api_create_deal(
    payload: CreateDealReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.create_deal(
            group_chat_id=payload.group_chat_id,
            buyer_id=user["owner_user_id"],
            buyer_username=user.get("username"),
            seller_id=payload.seller_id,
            seller_username=payload.seller_username,
            item_description=payload.item_description,
            amount=payload.amount,
            fee_amount=payload.fee_amount,
            preferred_admin_id=payload.preferred_admin_id,
            buyer_wallet=payload.buyer_wallet,
            seller_wallet=payload.seller_wallet,
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/deals/{deal_id}/offer")
async def api_respond_offer(
    deal_id: str,
    accept: bool = Query(...),
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.respond_to_deal_offer(
            deal_id=deal_id, admin_id=user["owner_user_id"], accept=accept
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/deals/{deal_id}/payment")
async def api_submit_payment(
    deal_id: str,
    payload: SubmitPaymentReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.submit_buyer_payment(
            deal_id=deal_id,
            buyer_id=user["owner_user_id"],
            payment_method=payload.payment_method,
            trx_id=payload.trx_id,
            has_screenshot_only=payload.has_screenshot_only,
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/deals/{deal_id}/review-payment")
async def api_review_payment(
    deal_id: str,
    payload: ReviewPaymentReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.admin_review_payment(
            deal_id=deal_id,
            admin_id=user["owner_user_id"],
            approve=payload.approve,
            reason=payload.reason,
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/deals/{deal_id}/deliver")
async def api_mark_delivered(
    deal_id: str,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.seller_mark_delivered(deal_id=deal_id, seller_id=user["owner_user_id"])
    except Exception as exc:
        _raise_http(exc)


@router.post("/deals/{deal_id}/confirm")
async def api_confirm_delivery(
    deal_id: str,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.buyer_confirm_delivery(deal_id=deal_id, buyer_id=user["owner_user_id"])
    except Exception as exc:
        _raise_http(exc)


@router.post("/deals/{deal_id}/release")
async def api_release_funds(
    deal_id: str,
    payload: ReleaseFundsReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.admin_release_funds(
            deal_id=deal_id,
            admin_id=user["owner_user_id"],
            release_trx_id=payload.release_trx_id,
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/deals/{deal_id}/dispute")
async def api_open_dispute(
    deal_id: str,
    payload: DisputeReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.open_dispute(
            deal_id=deal_id, actor_id=user["owner_user_id"], reason=payload.reason
        )
    except Exception as exc:
        _raise_http(exc)


# -- Ledger & Reports --


@router.get("/ledger/admin")
async def api_admin_dashboard(
    admin_id: int | None = Query(None),
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    uid = user["owner_user_id"]
    try:
        return await esc.get_admin_dashboard(actor_id=uid, admin_id=admin_id or uid)
    except Exception as exc:
        _raise_http(exc)


@router.get("/ledger/owner-summary")
async def api_owner_summary(
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.get_owner_summary(owner_id=user["owner_user_id"])
    except Exception as exc:
        _raise_http(exc)


@router.get("/ledger/daily-report")
async def api_daily_report(
    date: str | None = Query(None),
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    try:
        return await esc.get_daily_report(actor_id=user["owner_user_id"], date_str=date)
    except Exception as exc:
        _raise_http(exc)


# -- Group Moderation & Scammer Registry --


@router.post("/moderation/warn")
async def api_issue_warning(
    payload: WarnReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    _, mod = _get_services()
    try:
        return await mod.issue_warning(issued_by=user["owner_user_id"], **payload.model_dump())
    except Exception as exc:
        _raise_http(exc)


@router.post("/moderation/ban")
async def api_ban_user(
    payload: BanReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    _, mod = _get_services()
    try:
        row = await mod.ban_user(banned_by=user["owner_user_id"], **payload.model_dump())
        return {"ok": True, "ban": row}
    except Exception as exc:
        _raise_http(exc)


@router.post("/moderation/unban")
async def api_unban_user(
    group_chat_id: int = Query(...),
    target_user_id: int = Query(...),
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    _, mod = _get_services()
    try:
        return await mod.unban_user(
            group_chat_id=group_chat_id,
            target_user_id=target_user_id,
            owner_id=user["owner_user_id"],
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/scammers")
async def api_add_scammer(
    payload: ScammerAddReq,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    _, mod = _get_services()
    try:
        row = await mod.add_scammer(actor_id=user["owner_user_id"], **payload.model_dump())
        return {"ok": True, "scammer": row}
    except Exception as exc:
        _raise_http(exc)


@router.get("/scammers/check")
async def api_check_scammer(
    telegram_user_id: int | None = Query(None),
    username: str | None = Query(None),
    wallet_number: str | None = Query(None),
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    _, mod = _get_services()
    hits = await mod.check_scammer(
        telegram_user_id=telegram_user_id,
        username=username,
        wallet_number=wallet_number,
    )
    return {"matched": bool(hits), "matches": hits}


@router.get("/audit-logs")
async def api_audit_logs(
    limit: int = Query(30, ge=1, le=100),
    entity_id: str | None = Query(None),
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    esc, _ = _get_services()
    if not esc.is_owner(user["owner_user_id"]):
        raise HTTPException(status_code=403, detail="Owner-only audit logs.")
    logs = await esc.store.list_audit_logs(limit=limit, entity_id=entity_id)
    return {"logs": logs}
