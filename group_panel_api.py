from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field

from escrow_service import EscrowPermissionError, EscrowValidationError
from group_agent_brain import GroupAgentMessage
from webapp_api import get_verified_user

logger = logging.getLogger("nexapilot.group_panel_api")

router = APIRouter(prefix="/api/group-panel", tags=["NexaPilot Per-Group Control Panel"])

_panel_runtime: dict[str, Any] = {
    "panel_service": None,
    "group_agent": None,
    "bot": None,
}


def configure_group_panel_runtime(*, panel_service: Any, group_agent: Any = None, bot: Any = None) -> None:
    _panel_runtime["panel_service"] = panel_service
    _panel_runtime["group_agent"] = group_agent
    _panel_runtime["bot"] = bot


def _get_panel_service() -> Any:
    svc = _panel_runtime.get("panel_service")
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Group Control Panel service is initializing.",
        )
    return svc


def _verified_uid(user: dict[str, Any]) -> int:
    raw = user.get("owner_user_id")
    if raw is None:
        raw = user.get("id")
    if raw is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="টেলিগ্রাম ইউজার পরিচয় যাচাই করা যায়নি। অনুগ্রহ করে Mini App বন্ধ করে আবার খুলুন।",
        )
    return int(raw)


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, EscrowPermissionError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if isinstance(exc, EscrowValidationError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    logger.exception("Group panel API unexpected error: %s", exc)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="দুঃখিত, এই মুহূর্তে প্যানেল লোড করতে সমস্যা হয়েছে। অনুগ্রহ করে একটু পর আবার চেষ্টা করুন।",
    ) from exc


# --- Request Schemas ---

class ClaimGroupRequest(BaseModel):
    group_title: str = ""
    group_username: str | None = None


class WizardStepRequest(BaseModel):
    step: str
    step_data: dict[str, Any] = Field(default_factory=dict)


class ActivateGroupRequest(BaseModel):
    post_announcement: bool = False


class SubmitBillingPaymentRequest(BaseModel):
    plan_code: str
    payment_method: str = "bkash"
    amount_bdt: float
    trx_id: str


class ReviewBillingPaymentRequest(BaseModel):
    approve: bool
    note: str = ""


class UpdateGroupSettingsRequest(BaseModel):
    updates: dict[str, Any] = Field(default_factory=dict)


class UpdatePlanConfigRequest(BaseModel):
    updates: dict[str, Any] = Field(default_factory=dict)


class TestAgentQuestionRequest(BaseModel):
    question: str


class AdminPermissionsRequest(BaseModel):
    target_admin_id: int
    permissions: dict[str, bool] = Field(default_factory=dict)


# --- Endpoints (ALL enforce Telegram Mini App initData verification via get_verified_user) ---

@router.get("/home")
async def group_panel_home(user: dict[str, Any] = Depends(get_verified_user)) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        uid = _verified_uid(user)
        managed = await svc.list_user_managed_groups(uid)
        plans = await svc.list_plans()
        add_info = svc.build_add_to_group_link("trial")
        return {
            "ok": True,
            "viewer": {
                "user_id": uid,
                "username": user.get("username"),
                "first_name": user.get("first_name"),
            },
            "intro_bn": svc.get_home_intro_bn(),
            "is_platform_owner": svc.esc.is_owner(uid),
            "managed_groups": managed,
            "plans": plans,
            "add_to_group": add_info,
        }
    except Exception as exc:
        _raise_http(exc)


@router.get("/plans")
async def group_panel_plans(user: dict[str, Any] = Depends(get_verified_user)) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        _verified_uid(user)
        return {"ok": True, "plans": await svc.list_plans(), "add_to_group": svc.build_add_to_group_link("trial")}
    except Exception as exc:
        _raise_http(exc)


@router.post("/groups/{group_chat_id}/claim")
async def claim_existing_group(
    group_chat_id: int,
    body: ClaimGroupRequest,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    bot = _panel_runtime.get("bot")
    synced_admins = None
    bot_perms = None
    if bot is not None and hasattr(bot, "_fetch_telegram_group_admins"):
        try:
            synced_admins = await bot._fetch_telegram_group_admins(group_chat_id)
            for a in synced_admins:
                if a.get("is_self"):
                    bot_perms = {
                        "is_admin": True,
                        "can_delete_messages": bool(a.get("can_delete_messages")),
                        "can_restrict_members": bool(a.get("can_restrict_members")),
                        "can_pin_messages": bool(a.get("can_pin_messages")),
                    }
        except Exception:
            pass
    try:
        return await svc.claim_existing_group(
            group_chat_id=group_chat_id,
            actor_user_id=_verified_uid(user),
            group_title=body.group_title,
            group_username=body.group_username,
            synced_admins=synced_admins,
            bot_permissions=bot_perms,
        )
    except Exception as exc:
        _raise_http(exc)


@router.get("/groups/{group_chat_id}/section/{section}")
async def get_group_panel_section(
    group_chat_id: int,
    section: str,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        data = await svc.get_group_panel_section(group_chat_id, _verified_uid(user), section)
        return {"ok": True, **data}
    except Exception as exc:
        _raise_http(exc)


@router.get("/groups/{group_chat_id}/accounting/csv")
async def export_group_accounting_csv(
    group_chat_id: int,
    user: dict[str, Any] = Depends(get_verified_user),
) -> Response:
    svc = _get_panel_service()
    try:
        csv_text = await svc.export_group_accounting_csv(group_chat_id, _verified_uid(user))
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename=nexapilot_group_{abs(group_chat_id)}_accounting.csv"},
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/groups/{group_chat_id}/wizard")
async def save_wizard_step(
    group_chat_id: int,
    body: WizardStepRequest,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        return await svc.advance_wizard_step(
            group_chat_id=group_chat_id,
            actor_user_id=_verified_uid(user),
            step=body.step,
            step_data=body.step_data,
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/groups/{group_chat_id}/activate")
async def activate_group(
    group_chat_id: int,
    body: ActivateGroupRequest,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        res = await svc.activate_group(
            group_chat_id=group_chat_id,
            actor_user_id=_verified_uid(user),
            post_announcement=body.post_announcement,
        )
        bot = _panel_runtime.get("bot")
        if res.get("activated") and res.get("launch_announcement_bn") and bot is not None:
            try:
                from bot import RichText
                await bot.send_ui(group_chat_id, RichText().line(str(res["launch_announcement_bn"])))
            except Exception:
                pass
        return res
    except Exception as exc:
        _raise_http(exc)


@router.post("/groups/{group_chat_id}/verify-perms")
async def verify_bot_perms(
    group_chat_id: int,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    bot = _panel_runtime.get("bot")
    bot_perms: dict[str, Any] = {}
    if bot is not None and hasattr(bot, "_fetch_telegram_group_admins"):
        try:
            synced = await bot._fetch_telegram_group_admins(group_chat_id)
            for a in synced:
                if a.get("is_self"):
                    bot_perms = {
                        "is_admin": True,
                        "can_delete_messages": bool(a.get("can_delete_messages")),
                        "can_restrict_members": bool(a.get("can_restrict_members")),
                        "can_pin_messages": bool(a.get("can_pin_messages")),
                    }
        except Exception:
            pass
    try:
        return await svc.recheck_bot_permissions(
            group_chat_id=group_chat_id,
            actor_user_id=_verified_uid(user),
            bot_permissions=bot_perms,
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/groups/{group_chat_id}/settings")
async def update_group_settings(
    group_chat_id: int,
    body: UpdateGroupSettingsRequest,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        return await svc.update_group_settings(
            group_chat_id=group_chat_id,
            actor_user_id=_verified_uid(user),
            updates=body.updates,
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/groups/{group_chat_id}/permissions")
async def set_admin_permissions(
    group_chat_id: int,
    body: AdminPermissionsRequest,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        rec = await svc.set_admin_panel_permissions(
            group_chat_id=group_chat_id,
            owner_user_id=_verified_uid(user),
            target_admin_id=body.target_admin_id,
            permissions=body.permissions,
        )
        return {"ok": True, "permissions": rec}
    except Exception as exc:
        _raise_http(exc)


@router.post("/groups/{group_chat_id}/billing/trial")
async def start_group_trial(
    group_chat_id: int,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        sub = await svc.activate_trial(group_chat_id, _verified_uid(user))
        return {"ok": True, "subscription": sub}
    except Exception as exc:
        _raise_http(exc)


@router.post("/groups/{group_chat_id}/billing/submit")
async def submit_group_billing(
    group_chat_id: int,
    body: SubmitBillingPaymentRequest,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        pay = await svc.submit_plan_payment(
            group_chat_id=group_chat_id,
            payer_user_id=_verified_uid(user),
            plan_code=body.plan_code,
            payment_method=body.payment_method,
            amount_bdt=body.amount_bdt,
            trx_id=body.trx_id,
        )
        return {"ok": True, "payment": pay}
    except Exception as exc:
        _raise_http(exc)


@router.post("/groups/{group_chat_id}/test-agent")
async def test_group_agent_question(
    group_chat_id: int,
    body: TestAgentQuestionRequest,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        await svc.authorize_group_panel(group_chat_id, _verified_uid(user), required_perm="can_manage_rules")
        agent = _panel_runtime.get("group_agent") or svc.group_agent
        if agent is None:
            return {"ok": True, "reply_text": "Agent is initializing."}
        prof = await svc.store.get_group_agent_profile(group_chat_id) or {}
        res = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=group_chat_id,
                group_title=str(prof.get("group_title") or f"Group {group_chat_id}"),
                sender_id=_verified_uid(user),
                sender_username=user.get("username"),
                text=f"Nexa, {body.question.strip()}",
            )
        )
        return {"ok": True, "route": res.get("route"), "reply_text": res.get("reply_text") or ""}
    except Exception as exc:
        _raise_http(exc)


# --- Platform Owner Routes ---

@router.get("/platform/overview")
async def platform_overview(user: dict[str, Any] = Depends(get_verified_user)) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        return {"ok": True, **(await svc.get_platform_overview(_verified_uid(user)))}
    except Exception as exc:
        _raise_http(exc)


@router.post("/platform/payments/{payment_id}/review")
async def review_platform_payment(
    payment_id: str,
    body: ReviewBillingPaymentRequest,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        res = await svc.review_plan_payment(
            platform_owner_id=_verified_uid(user),
            payment_id=payment_id,
            approve=body.approve,
            note=body.note,
        )
        return {"ok": True, **res}
    except Exception as exc:
        _raise_http(exc)


@router.post("/platform/plans/{plan_code}")
async def update_platform_plan(
    plan_code: str,
    body: UpdatePlanConfigRequest,
    user: dict[str, Any] = Depends(get_verified_user),
) -> dict[str, Any]:
    svc = _get_panel_service()
    try:
        plan = await svc.update_plan_config(
            platform_owner_id=_verified_uid(user),
            plan_code=plan_code,
            updates=body.updates,
        )
        return {"ok": True, "plan": plan}
    except Exception as exc:
        _raise_http(exc)
