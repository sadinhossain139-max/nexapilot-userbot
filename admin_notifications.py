from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable

from escrow_service import mask_bd_wallet

logger = logging.getLogger("nexapilot.admin_notifications")

_BD_PHONE_RE = re.compile(r"\b(01[3-9]\d{8})\b")


def mask_wallets_in_text(text: str) -> str:
    """Automatically mask any 11-digit BD mobile wallet number in text (shows last 3 digits only)."""
    if not text:
        return ""
    return _BD_PHONE_RE.sub(lambda m: mask_bd_wallet(m.group(1)) or "********", str(text))


class AdminNotificationService:
    """
    Private Bot-DM Notification Router for Group Owners & Admins ONLY.

    Owner Rule (2026-12-15):
    - Admin-only operational notifications (new deal offer, payment TrxID received,
      dispute opened, moderation report, admin/rule change, scammer match, system failure)
      go privately to the relevant admin(s)/owner via bot DM.
    - Public deal negotiation, proposal cards, payment instructions (masked wallet),
      delivery/release status, and moderation results STAY in the group.
    - Never DMs all members; never moves buyer/seller into DM; never leaks full wallet/PIN/OTP.
    - If DM fails (admin hasn't started bot or blocked it), logs failure cleanly and returns
      a natural start-bot guidance line so the group/admin knows to /start @NexaPilotAppBot once.
    """

    def __init__(
        self,
        *,
        dm_sender: Callable[[int, str, list[dict[str, Any]] | None], Awaitable[bool]] | None = None,
        store: Any = None,
        bot_username: str = "NexaPilotAppBot",
    ) -> None:
        self.dm_sender = dm_sender
        self.store = store
        self.bot_username = str(bot_username or "NexaPilotAppBot").lstrip("@")
        # In-memory audit trail for diagnostics / testing (no secrets!)
        self.delivery_history: list[dict[str, Any]] = []

    async def notify_admins(
        self,
        *,
        group_chat_id: int,
        group_title: str = "",
        event_type: str,
        target_admin_ids: list[int],
        message_text: str,
        buttons: list[dict[str, Any]] | None = None,
        admin_usernames: dict[int, str] | None = None,
        lang: str = "bn",
    ) -> dict[str, Any]:
        """
        Send private DM to each relevant admin/owner (deduplicated).
        Returns delivery report including `start_bot_notice` if any admin could not receive DM.
        """
        safe_text = mask_wallets_in_text(message_text)
        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in target_admin_ids:
            try:
                uid = int(raw_id)
            except Exception:
                continue
            if uid > 0 and uid not in seen:
                seen.add(uid)
                unique_ids.append(uid)

        delivered: list[int] = []
        failed: list[int] = []
        errors: dict[int, str] = {}

        for admin_id in unique_ids:
            if self.dm_sender is None:
                failed.append(admin_id)
                errors[admin_id] = "dm_sender_not_configured"
                continue
            try:
                ok = await self.dm_sender(admin_id, safe_text, buttons)
                if ok:
                    delivered.append(admin_id)
                else:
                    failed.append(admin_id)
                    errors[admin_id] = "dm_send_returned_false"
            except Exception as exc:
                failed.append(admin_id)
                errors[admin_id] = f"{type(exc).__name__}: {str(exc)[:120]}"

        record = {
            "group_chat_id": int(group_chat_id),
            "group_title": group_title or f"Group {group_chat_id}",
            "event_type": str(event_type),
            "target_count": len(unique_ids),
            "delivered_ids": delivered,
            "failed_ids": failed,
        }
        self.delivery_history.append(record)
        if len(self.delivery_history) > 200:
            del self.delivery_history[:-200]

        start_bot_notice = ""
        if failed:
            logger.warning(
                "[ADMIN_DM_FAILED] group=%s event=%s failed_ids=%s errors=%s",
                group_chat_id,
                event_type,
                failed,
                errors,
            )
            await self._audit_failure(
                group_chat_id=group_chat_id,
                event_type=event_type,
                failed_ids=failed,
                errors=errors,
            )
            uname_map = admin_usernames or {}
            tags = [f"@{uname_map[uid].lstrip('@')}" for uid in failed if uname_map.get(uid)]
            who_bn = ", ".join(tags) if tags else "এডমিন"
            who_bl = ", ".join(tags) if tags else "Admin"
            bot_tag = f"@{self.bot_username}"
            start_bot_notice = {
                "bn": f"ℹ️ {who_bn}-কে প্রাইভেট DM পাঠানো যায়নি। ব্যক্তিগত নোটিফিকেশন পেতে {bot_tag}-এ একবার /start দিন।",
                "banglish": f"ℹ️ {who_bl}-ke private DM pathano jayni. Private notification pete {bot_tag}-e ekbar /start din.",
                "en": f"ℹ️ Could not send private DM to {who_bl}. Please open {bot_tag} and tap /start once to receive admin notifications.",
            }.get(lang, f"ℹ️ Please open {bot_tag} and tap /start once to receive admin DM notifications.")

        return {
            "delivered_ids": delivered,
            "failed_ids": failed,
            "errors": errors,
            "start_bot_notice": start_bot_notice,
            "text_sent": safe_text,
        }

    async def notify_user_dm(
        self,
        *,
        user_id: int,
        message_text: str,
    ) -> bool:
        """Best-effort safe DM to a single user (e.g., moderation notice). Never raises."""
        if self.dm_sender is None or not user_id or int(user_id) <= 0:
            return False
        try:
            return bool(await self.dm_sender(int(user_id), mask_wallets_in_text(message_text), None))
        except Exception as exc:
            logger.debug("Best-effort user DM failed for %s: %s", user_id, exc)
            return False

    async def _audit_failure(
        self,
        *,
        group_chat_id: int,
        event_type: str,
        failed_ids: list[int],
        errors: dict[int, str],
    ) -> None:
        if self.store is None:
            return
        try:
            await self.store.create_audit_log(
                {
                    "actor_user_id": 0,
                    "actor_role": "system",
                    "action": "admin_dm_delivery_failed",
                    "entity_type": "admin_notification",
                    "entity_id": str(group_chat_id),
                    "details": {
                        "event_type": event_type,
                        "failed_ids": failed_ids,
                        "errors": errors,
                    },
                }
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Clean Event Message Formatters (exact system values, masked wallets)
    # ------------------------------------------------------------------

    @staticmethod
    def format_deal_offer_dm(
        *,
        group_title: str,
        deal_id: str,
        buyer_tag: str,
        seller_tag: str,
        item_name: str,
        amount_bdt: float,
        fee_bdt: float,
    ) -> str:
        amt = f"{amount_bdt:.0f}" if float(amount_bdt).is_integer() else f"{amount_bdt:.2f}"
        fee = f"{fee_bdt:.0f}" if float(fee_bdt).is_integer() else f"{fee_bdt:.2f}"
        return (
            f"🔔 নতুন Escrow ডিল অফার ({group_title})\n"
            f"• Deal ID: {deal_id}\n"
            f"• ক্রেতা: {buyer_tag} | বিক্রেতা: {seller_tag}\n"
            f"• আইটেম: {item_name}\n"
            f"• মূল্য: {amt} টাকা | ফি: {fee} টাকা\n"
            f"👉 পরবর্তী কাজ: গ্রুপে গিয়ে Accept/Decline করুন (অথবা নিচের বাটন ব্যবহার করুন)।"
        )

    @staticmethod
    def format_payment_submitted_dm(
        *,
        group_title: str,
        deal_id: str,
        buyer_tag: str,
        amount_bdt: float,
        trx_id: str,
    ) -> str:
        amt = f"{amount_bdt:.0f}" if float(amount_bdt).is_integer() else f"{amount_bdt:.2f}"
        return (
            f"💸 পেমেন্ট TrxID জমা পড়েছে ({group_title})\n"
            f"• Deal ID: {deal_id}\n"
            f"• ক্রেতা: {buyer_tag}\n"
            f"• পরিমাণ: {amt} টাকা\n"
            f"• TrxID: {trx_id}\n"
            f"👉 পরবর্তী কাজ: আপনার ওয়ালেট/SMS যাচাই করে Approve অথবা Reject করুন (ফলাফল গ্রুপ কার্ডে আপডেট হবে)।"
        )

    @staticmethod
    def format_dispute_opened_dm(
        *,
        group_title: str,
        deal_id: str,
        opened_by_tag: str,
        reason: str,
    ) -> str:
        return (
            f"⚖️ ডিসপিউট ওপেন হয়েছে ({group_title})\n"
            f"• Deal ID: {deal_id}\n"
            f"• অভিযোগকারী: {opened_by_tag}\n"
            f"• কারণ: {reason[:220]}\n"
            f"👉 পরবর্তী কাজ: গ্রুপে প্রমাণ যাচাই করে ন্যায্য সিদ্ধান্ত দিন।"
        )

    @staticmethod
    def format_moderation_report_dm(
        *,
        group_title: str,
        reporter_tag: str,
        target_tag: str,
        reason: str,
    ) -> str:
        return (
            f"📣 মেম্বার মডারেশন রিপোর্ট ({group_title})\n"
            f"• রিপোর্টার: {reporter_tag}\n"
            f"• অভিযুক্ত: {target_tag}\n"
            f"• বিবরণ: {reason[:240]}\n"
            f"👉 কোনো অটো-ব্যান করা হয়নি। গ্রুপে গিয়ে যাচাই করে সিদ্ধান্ত নিন।"
        )

    @staticmethod
    def format_admin_change_dm(
        *,
        group_title: str,
        actor_tag: str,
        action_summary: str,
    ) -> str:
        return (
            f"🛡️ গ্রুপ এডমিন/নিয়ম আপডেট ({group_title})\n"
            f"• পরিবর্তনকারী: {actor_tag}\n"
            f"• বিবরণ: {mask_wallets_in_text(action_summary)}"
        )
