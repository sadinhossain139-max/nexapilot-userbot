from __future__ import annotations

import logging
import re
from typing import Any

from escrow_service import (
    EscrowPermissionError,
    EscrowService,
    EscrowValidationError,
    VALID_FEE_PAYERS,
)
from group_moderation import GroupModerationService

logger = logging.getLogger("nexapilot.escrow_commands")

SLASH_COMMANDS: frozenset[str] = frozenset(
    {
        "deal",
        "trx",
        "warn",
        "mute",
        "ban",
        "scammer",
        "rate",
        "vote",
        "rules",
        "setrules",
        "setwelcome",
        "save",
        "notes",
        "filter",
        "stopfilter",
        "lock",
        "purge",
        "pin",
        "verify",
    }
)

GROUP_ONLY_ESCROW_COMMANDS: frozenset[str] = frozenset({"deal", "trx", "rate", "vote"})


def parse_command(text: str) -> tuple[str, str]:
    """Extract normalized slash command name (without leading / or @botname) and argument string."""
    raw = str(text or "").strip()
    if not raw.startswith("/"):
        return "", ""
    parts = raw.split(None, 1)
    cmd = parts[0].lstrip("/").split("@", 1)[0].strip().lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    return cmd, args


class EscrowSlashCommandRouter:
    """
    Phase 2 Slash Command Router (/deal, /trx, /warn, /mute, /ban, /scammer + Rose-replacement commands).
    Runs ALONGSIDE inline buttons, AI Agent, and Mini App (never replaces them).
    Strictly enforces GROUP-ONLY escrow rule and Owner/Admin permissions on every restricted command.
    """

    def __init__(
        self,
        *,
        escrow_service: EscrowService,
        moderation_service: GroupModerationService,
        ai_coordinator: Any = None,
    ) -> None:
        self.esc = escrow_service
        self.mod = moderation_service
        self.ai_coordinator = ai_coordinator

    async def execute(
        self,
        *,
        chat_id: int,
        actor_id: int | None,
        actor_username: str | None = None,
        sender_chat_id: int | None = None,
        text: str,
        reply_to_user_id: int | None = None,
        reply_to_username: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, Any]:
        cmd, args = parse_command(text)
        if cmd not in SLASH_COMMANDS:
            return {"handled": False, "ok": False, "reply": ""}

        # Anonymous Admin Safety Guard: applies to ALL escrow & moderation commands (zero state change!)
        from escrow_ai_coordinator import is_anonymous_admin_actor

        if is_anonymous_admin_actor(
            user_id=actor_id, sender_chat_id=sender_chat_id, chat_id=chat_id, username=actor_username
        ):
            if self.ai_coordinator is not None:
                anon = await self.ai_coordinator.check_and_warn_anonymous_admin(
                    chat_id=chat_id,
                    user_id=actor_id,
                    sender_chat_id=sender_chat_id,
                    username=actor_username,
                    attempted_action=f"slash_command:/{cmd}",
                )
                return {
                    "handled": True,
                    "ok": False,
                    "anonymous_blocked": True,
                    "reply": anon["warning_text"],
                }
            return {
                "handled": True,
                "ok": False,
                "anonymous_blocked": True,
                "reply": (
                    "⚠️ Anonymous Admin হিসেবে Escrow ডিল তৈরি, পেমেন্ট Approve বা মডারেশন কমান্ড চালানো যাবে না।\n"
                    "গ্রুপ Admin সেটিংস থেকে 'Remain Anonymous' বন্ধ করে নিজের অ্যাকাউন্ট থেকে চেষ্টা করুন।"
                ),
            }

        # Owner Rule (2026-12-15): Escrow deals & money communication happen in the GROUP ONLY, never DM/inbox.
        if cmd in GROUP_ONLY_ESCROW_COMMANDS and int(chat_id) >= 0:
            return {
                "handled": True,
                "ok": False,
                "dm_blocked": True,
                "reply": (
                    "🚫 Escrow ডিল ও টাকা-পয়সার কোনো লেনদেন বটের ইনবক্স/DM-এ হয় না।\n"
                    "সব ডিল, পেমেন্ট, TrxID ও কনফার্মেশন শুধুমাত্র টেলিগ্রাম গ্রুপেই হবে — অনুগ্রহ করে গ্রুপে গিয়ে কমান্ড ব্যবহার করুন।"
                ),
            }

        assert actor_id is not None
        try:
            if cmd == "deal":
                return await self._cmd_deal(chat_id, int(actor_id), actor_username, args, reply_to_user_id, reply_to_username)
            if cmd == "trx":
                return await self._cmd_trx(actor_id, args)
            if cmd == "warn":
                return await self._cmd_warn(chat_id, actor_id, args, reply_to_user_id, reply_to_username)
            if cmd == "mute":
                return await self._cmd_mute(chat_id, actor_id, args, reply_to_user_id)
            if cmd == "ban":
                return await self._cmd_ban(chat_id, actor_id, args, reply_to_user_id, reply_to_username)
            if cmd == "scammer":
                return await self._cmd_scammer(actor_id, args, reply_to_user_id, reply_to_username)
            if cmd == "rate":
                return await self._cmd_rate(actor_id, args)
            if cmd == "vote":
                return await self._cmd_vote(actor_id, args)
            if cmd == "rules":
                return await self._cmd_rules(chat_id)
            if cmd == "setrules":
                await self.mod.set_rules(group_chat_id=chat_id, actor_id=actor_id, text=args)
                return {"handled": True, "ok": True, "reply": "✅ গ্রুপের নিয়ম (Rules) আপডেট করা হয়েছে।"}
            if cmd == "setwelcome":
                await self.mod.set_welcome(group_chat_id=chat_id, actor_id=actor_id, text=args)
                return {"handled": True, "ok": True, "reply": "✅ Welcome মেসেজ সেভ করা হয়েছে।"}
            if cmd == "save":
                p = args.split(None, 1)
                if len(p) < 2:
                    raise EscrowValidationError("ব্যবহার: /save <note_name> <content>")
                row = await self.mod.save_note(group_chat_id=chat_id, actor_id=actor_id, note_name=p[0], content=p[1])
                return {"handled": True, "ok": True, "reply": f"✅ নোট `#{row['note_name']}` সেভ হয়েছে।"}
            if cmd == "notes":
                notes = await self.mod.list_notes(chat_id)
                if not notes:
                    return {"handled": True, "ok": True, "reply": "কোনো নোট সেভ করা নেই।"}
                names = ", ".join(f"#{n['note_name']}" for n in notes)
                return {"handled": True, "ok": True, "reply": f"📝 সেভ করা নোটসমূহ: {names}"}
            if cmd == "filter":
                p = args.split(None, 1)
                if len(p) < 2:
                    raise EscrowValidationError("ব্যবহার: /filter <keyword> <reply_text>")
                row = await self.mod.add_filter(group_chat_id=chat_id, actor_id=actor_id, keyword=p[0], reply_text=p[1])
                return {"handled": True, "ok": True, "reply": f"✅ ফিল্টার `{row['keyword']}` চালু হয়েছে।"}
            if cmd == "stopfilter":
                if not args:
                    raise EscrowValidationError("ব্যবহার: /stopfilter <keyword>")
                deleted = await self.mod.remove_filter(group_chat_id=chat_id, actor_id=actor_id, keyword=args.split()[0])
                return {"handled": True, "ok": True, "reply": "✅ ফিল্টার বন্ধ করা হয়েছে।" if deleted else "এই ফিল্টারটি পাওয়া যায়নি।"}
            if cmd == "lock":
                return await self._cmd_lock(chat_id, actor_id, args)
            if cmd == "purge":
                cnt = int(args.split()[0]) if args and args.split()[0].isdigit() else 10
                res = await self.mod.authorize_purge(group_chat_id=chat_id, actor_id=actor_id, count=cnt)
                return {"handled": True, "ok": True, "telegram_action": "purge", "count": res["count"], "reply": f"🧹 {res['count']}টি মেসেজ মুছে ফেলা হচ্ছে।"}
            if cmd == "pin":
                if not reply_to_message_id:
                    raise EscrowValidationError("যে মেসেজটি পিন করবেন, সেটিতে রিপ্লাই দিয়ে `/pin` লিখুন।")
                res = await self.mod.authorize_pin(group_chat_id=chat_id, actor_id=actor_id, message_id=reply_to_message_id)
                return {"handled": True, "ok": True, "telegram_action": "pin", "message_id": res["message_id"], "reply": "📌 মেসেজটি পিন করা হয়েছে।"}
            if cmd == "verify":
                res = await self.mod.verify_captcha_answer(group_chat_id=chat_id, user_id=actor_id, answer=args)
                if res.get("verified"):
                    return {"handled": True, "ok": True, "telegram_action": "unmute_verified", "reply": "✅ ভেরিফিকেশন সফল! আপনি এখন গ্রুপে মেসেজ করতে পারবেন।"}
                return {"handled": True, "ok": False, "reply": f"❌ ভেরিফিকেশন ব্যর্থ ({res.get('status')}). সঠিক উত্তর দিয়ে আবার চেষ্টা করুন।"}
        except EscrowPermissionError as exc:
            return {"handled": True, "ok": False, "permission_denied": True, "reply": f"🚫 অনুমতি নেই: {exc}"}
        except EscrowValidationError as exc:
            return {"handled": True, "ok": False, "reply": f"⚠️ {exc}"}
        except Exception as exc:
            logger.warning("Slash command /%s failed: %s", cmd, exc)
            return {"handled": True, "ok": False, "reply": f"⚠️ কমান্ড কার্যকর করা যায়নি: {exc}"}

        return {"handled": False, "ok": False, "reply": ""}

    async def _cmd_deal(
        self,
        chat_id: int,
        actor_id: int,
        actor_username: str | None,
        args: str,
        reply_to_user_id: int | None,
        reply_to_username: str | None,
    ) -> dict[str, Any]:
        """
        Usage:
          /deal NP-XXXX  (check existing deal status)
          /deal <seller_id> <amount> [buyer|seller|split] <item description>
          (or reply to seller's message: /deal <amount> [buyer|seller|split] <item description>)
        """
        tokens = args.split()
        if not tokens:
            raise EscrowValidationError(
                "ব্যবহার: বিক্রেতার মেসেজে রিপ্লাই দিয়ে `/deal <টাকা> [buyer|seller|split] <আইটেম>` "
                "অথবা `/deal @username <টাকা> [buyer|seller|split] <আইটেম>` অথবা `/deal NP-XXXX`"
            )

        if len(tokens) == 1 and tokens[0].upper().startswith("NP-"):
            deal = await self.esc.store.get_deal(tokens[0].upper())
            if not deal:
                raise EscrowValidationError(f"ডিল `{tokens[0].upper()}` পাওয়া যায়নি।")
            return {
                "handled": True,
                "ok": True,
                "deal": deal,
                "reply": (
                    f"📦 ডিল {deal['id']} | অবস্থা: {deal['status']}\n"
                    f"টাকা: {deal['amount']}৳ | ফি: {deal['fee_amount']}৳ ({deal.get('fee_payer', 'seller')})\n"
                    f"ক্রেতা দেবে: {deal.get('buyer_total_payable') or deal['amount']}৳ | বিক্রেতা পাবে: {deal['seller_payout']}৳"
                ),
            }

        seller_id: int | None = None
        seller_username = reply_to_username
        idx = 0
        if tokens[0].startswith("@") and len(tokens[0]) >= 2:
            uname_raw = tokens[0].lstrip("@")
            if self.ai_coordinator is None:
                raise EscrowValidationError(
                    f"`@{uname_raw}`-কে খুঁজে পাওয়া যায়নি। অনুগ্রহ করে বিক্রেতার মেসেজে **Reply** দিয়ে `/deal` করুন।"
                )
            resolved, err_msg = await self.ai_coordinator.resolve_seller_by_username(
                group_chat_id=chat_id, username=uname_raw, buyer_id=actor_id
            )
            if err_msg or resolved is None:
                raise EscrowValidationError(
                    err_msg or f"`@{uname_raw}`-কে এই গ্রুপে পাওয়া যায়নি। অনুগ্রহ করে বিক্রেতার মেসেজে Reply দিয়ে চেষ্টা করুন।"
                )
            seller_id = int(resolved.user_id)
            seller_username = resolved.username or uname_raw
            idx = 1
        elif reply_to_user_id is not None and not (
            tokens[0].isdigit() and len(tokens) >= 3 and re.match(r"^\d+(\.\d+)?$", tokens[1])
        ):
            seller_id = int(reply_to_user_id)
        elif tokens[0].isdigit():
            seller_id = int(tokens[0])
            idx = 1
        else:
            raise EscrowValidationError(
                "কার সাথে ডিল করবেন বোঝা যায়নি। অনুগ্রহ করে বিক্রেতাকে `@username` দিয়ে মেনশন করুন অথবা বিক্রেতার মেসেজে **Reply** দিয়ে `/deal` করুন।"
            )

        if idx >= len(tokens):
            raise EscrowValidationError("ডিলের পরিমাণ (টাকা) দিন।")
        try:
            amount = float(tokens[idx].replace(",", ""))
        except ValueError as exc:
            raise EscrowValidationError("সঠিক সংখ্যায় টাকার পরিমাণ দিন।") from exc
        idx += 1

        fee_payer = "seller"
        if idx < len(tokens) and tokens[idx].lower() in VALID_FEE_PAYERS:
            fee_payer = tokens[idx].lower()
            idx += 1

        item_desc = " ".join(tokens[idx:]).strip() or "Escrow Deal"
        res = await self.esc.create_deal(
            group_chat_id=chat_id,
            buyer_id=actor_id,
            buyer_username=actor_username,
            seller_id=seller_id,
            seller_username=seller_username,
            item_description=item_desc,
            amount=amount,
            fee_payer=fee_payer,
        )
        if res.get("scammer_alert"):
            return {
                "handled": True,
                "ok": False,
                "scammer_alert": True,
                "result": res,
                "reply": f"🚨 স্ক্যামার অ্যালার্ট! ডিল {res['deal']['id']} বাতিল করা হয়েছে। একজন পক্ষ Scammer Registry-তে আছে।",
            }
        deal = res["deal"]
        adm = res.get("assigned_admin") or {}
        trust = res.get("party_trust") or {}
        s_trust = trust.get("seller") or {}
        a_trust = trust.get("assigned_admin") or {}
        from escrow_service import format_user_mention

        buyer_tag = format_user_mention(deal.get("buyer_id"), deal.get("buyer_username"))
        seller_tag = format_user_mention(deal.get("seller_id"), deal.get("seller_username"))
        admin_tag = format_user_mention(
            deal.get("assigned_admin_id"), adm.get("username"), adm.get("display_name")
        )
        return {
            "handled": True,
            "ok": True,
            "result": res,
            "group_offer_deal_id": deal["id"],
            "reply": (
                f"✅ নতুন Escrow ডিল তৈরি হয়েছে: {deal['id']}\n"
                f"ক্রেতা: {buyer_tag} | বিক্রেতা: {seller_tag}\n"
                f"আইটেম: {deal['item_description']}\n"
                f"মূল্য: {deal['amount']}৳ | ফি: {deal['fee_amount']}৳ (ফি দেবে: {deal['fee_payer']})\n"
                f"ক্রেতা পাঠাবে: {deal['buyer_total_payable']}৳ | বিক্রেতা পাবে: {deal['seller_payout']}৳\n"
                f"সেলার ট্রাস্ট: {s_trust.get('trust_score', 50)}/100 (★{s_trust.get('avg_rating', 0)})\n"
                f"নির্ধারিত এডমিন: {admin_tag} (ট্রাস্ট {a_trust.get('trust_score', 50)}/100) — ৫ মিনিটের মধ্যে গ্রুপেই Accept করুন।"
            ),
        }

    async def _cmd_trx(self, actor_id: int, args: str) -> dict[str, Any]:
        """Group-only TrxID submission: /trx <NP-XXXX> <bkash|nagad> <TrxID>"""
        p = args.split()
        if len(p) < 3:
            raise EscrowValidationError("ব্যবহার: `/trx <NP-XXXX> <bkash|nagad> <TrxID>`")
        deal_id, method, trx_id = p[0].upper(), p[1].lower(), p[2]
        res = await self.esc.submit_buyer_payment(
            deal_id=deal_id,
            buyer_id=actor_id,
            payment_method=method,
            trx_id=trx_id,
        )
        deal = res["deal"]
        adm = await self.esc.store.get_escrow_admin(int(deal["assigned_admin_id"])) if deal.get("assigned_admin_id") else None
        from escrow_service import format_user_mention

        admin_tag = format_user_mention(
            deal.get("assigned_admin_id"),
            adm.get("username") if adm else None,
            adm.get("display_name") if adm else None,
        )
        return {
            "handled": True,
            "ok": True,
            "result": res,
            "group_pay_deal_id": deal["id"],
            "reply": (
                f"🧾 TrxID জমা হয়েছে — ডিল {deal['id']}\n"
                f"মাধ্যম: {method.upper()} | TrxID: `{deal.get('payment_trx_id')}`\n"
                f"প্রত্যাশিত টাকা: {deal.get('buyer_total_payable') or deal.get('amount')}৳\n"
                f"এডমিন {admin_tag}: টাকা যাচাই করে নিচের বোতামে Approve / Reject চাপুন।"
            ),
        }

    async def _cmd_warn(
        self,
        chat_id: int,
        actor_id: int,
        args: str,
        reply_to_user_id: int | None,
        reply_to_username: str | None,
    ) -> dict[str, Any]:
        tokens = args.split(None, 1)
        if reply_to_user_id is not None:
            target_uid = int(reply_to_user_id)
            reason = args.strip() or "গ্রুপের নিয়ম ভঙ্গ"
        elif tokens and tokens[0].isdigit():
            target_uid = int(tokens[0])
            reason = tokens[1].strip() if len(tokens) > 1 else "গ্রুপের নিয়ম ভঙ্গ"
        else:
            raise EscrowValidationError("ব্যবহার: মেসেজে রিপ্লাই দিয়ে `/warn <কারণ>` অথবা `/warn <user_id> <কারণ>`")

        res = await self.mod.issue_warning(
            group_chat_id=chat_id,
            target_user_id=target_uid,
            target_username=reply_to_username,
            reason=reason,
            issued_by=actor_id,
        )
        return {
            "handled": True,
            "ok": True,
            "result": res,
            "reply": f"⚠️ সতর্কবার্তা #{res['warning_number']} ({res['punishment']}) — User {target_uid}: {reason}",
        }

    async def _cmd_mute(
        self, chat_id: int, actor_id: int, args: str, reply_to_user_id: int | None
    ) -> dict[str, Any]:
        tokens = args.split()
        if reply_to_user_id is not None:
            target_uid = int(reply_to_user_id)
            mins = int(tokens[0]) if tokens and tokens[0].isdigit() else 60
            reason = " ".join(tokens[1:]).strip() if len(tokens) > 1 else "Admin mute"
        elif len(tokens) >= 1 and tokens[0].isdigit():
            target_uid = int(tokens[0])
            mins = int(tokens[1]) if len(tokens) >= 2 and tokens[1].isdigit() else 60
            reason = " ".join(tokens[2:]).strip() if len(tokens) > 2 else "Admin mute"
        else:
            raise EscrowValidationError("ব্যবহার: রিপ্লাই দিয়ে `/mute [মিনিট] [কারণ]` অথবা `/mute <user_id> [মিনিট] [কারণ]`")

        row = await self.mod.mute_user(
            group_chat_id=chat_id,
            target_user_id=target_uid,
            duration_minutes=mins,
            reason=reason,
            muted_by=actor_id,
        )
        return {
            "handled": True,
            "ok": True,
            "telegram_action": "mute",
            "target_user_id": target_uid,
            "duration_minutes": mins,
            "result": row,
            "reply": f"🔇 User {target_uid} কে {mins} মিনিটের জন্য মিউট করা হয়েছে। কারণ: {reason}",
        }

    async def _cmd_ban(
        self,
        chat_id: int,
        actor_id: int,
        args: str,
        reply_to_user_id: int | None,
        reply_to_username: str | None,
    ) -> dict[str, Any]:
        tokens = args.split(None, 1)
        if reply_to_user_id is not None:
            target_uid = int(reply_to_user_id)
            reason = args.strip() or "Scam / Severe rule violation"
        elif tokens and tokens[0].isdigit():
            target_uid = int(tokens[0])
            reason = tokens[1].strip() if len(tokens) > 1 else "Scam / Severe rule violation"
        else:
            raise EscrowValidationError("ব্যবহার: রিপ্লাই দিয়ে `/ban <কারণ>` অথবা `/ban <user_id> <কারণ>`")

        res = await self.mod.federation_ban_scammer(
            actor_id=actor_id,
            source_group_id=chat_id,
            target_user_id=target_uid,
            target_username=reply_to_username,
            reason=reason,
            evidence=f"Slash /ban in group {chat_id}",
            add_to_scammer_registry=False,
        )
        synced = len(res["synced_group_ids"])
        return {
            "handled": True,
            "ok": True,
            "telegram_action": "ban",
            "target_user_id": target_uid,
            "synced_group_ids": res["synced_group_ids"],
            "result": res,
            "reply": f"🔨 User {target_uid} ব্যান হয়েছে ({synced}টি যুক্ত গ্রুপে কার্যকর)। কারণ: {reason}",
        }

    async def _cmd_scammer(
        self,
        actor_id: int,
        args: str,
        reply_to_user_id: int | None,
        reply_to_username: str | None,
    ) -> dict[str, Any]:
        """
        Usage:
          /scammer check <uid|@username|01XXXXXXXXX>  (anyone can check)
          /scammer add <uid|01XXXXXXXXX> <reason>     (Admin/Owner only)
        """
        tokens = args.split()
        if not tokens:
            raise EscrowValidationError("ব্যবহার: `/scammer check <ID/@user/নম্বর>` অথবা (Admin) `/scammer add <ID/নম্বর> <কারণ>`")

        sub = tokens[0].lower()
        if sub == "check":
            q = tokens[1] if len(tokens) > 1 else (str(reply_to_user_id) if reply_to_user_id else "")
            if not q:
                raise EscrowValidationError("চেক করার জন্য User ID, @username, অথবা বিকাশ/নগদ নম্বর দিন।")
            uid = int(q) if q.isdigit() and not q.startswith("01") else None
            wallet = q if re.match(r"^(?:\+?88)?01[3-9]\d{8}$", q) else None
            uname = q.lstrip("@") if uid is None and wallet is None else None
            hits = await self.mod.check_scammer(telegram_user_id=uid, username=uname, wallet_number=wallet)
            if hits:
                return {
                    "handled": True,
                    "ok": True,
                    "matched": True,
                    "matches": hits,
                    "reply": f"🚨 সতর্কতা! `{q}` Scammer Registry-তে পাওয়া গেছে ({len(hits)}টি রেকর্ড)। কোনো লেনদেন করবেন না!",
                }
            return {"handled": True, "ok": True, "matched": False, "matches": [], "reply": f"✅ `{q}` Scammer Registry-তে পাওয়া যায়নি।"}

        if sub == "add":
            rest = tokens[1:]
            uid: int | None = reply_to_user_id
            wallets: list[str] = []
            unames: list[str] = [reply_to_username] if reply_to_username else []
            reason_start = 0
            if rest:
                first = rest[0]
                if re.match(r"^(?:\+?88)?01[3-9]\d{8}$", first):
                    wallets.append(first)
                    reason_start = 1
                elif first.isdigit():
                    uid = int(first)
                    reason_start = 1
                elif first.startswith("@"):
                    unames.append(first.lstrip("@"))
                    reason_start = 1
            reason = " ".join(rest[reason_start:]).strip() or "Reported scammer"
            row = await self.mod.add_scammer(
                actor_id=actor_id,
                telegram_user_id=uid,
                usernames=[u for u in unames if u],
                wallet_numbers=wallets,
                scam_pattern=reason,
                evidence=f"Added via /scammer add by {actor_id}",
            )
            return {
                "handled": True,
                "ok": True,
                "result": row,
                "reply": f"🚨 Scammer Registry-তে যুক্ত হয়েছে (ID #{row['id']}).",
            }

        raise EscrowValidationError("ব্যবহার: `/scammer check <query>` অথবা `/scammer add <id/wallet> <reason>`")

    async def _cmd_rate(self, actor_id: int, args: str) -> dict[str, Any]:
        # /rate <DEAL_ID> <target_user_id> <1-5> [comment]
        p = args.split(None, 3)
        if len(p) < 3 or not p[1].isdigit() or not p[2].isdigit():
            raise EscrowValidationError("ব্যবহার: `/rate <NP-XXXX> <user_id> <1-5> [মন্তব্য]`")
        res = await self.esc.submit_deal_rating(
            deal_id=p[0],
            rater_id=actor_id,
            target_user_id=int(p[1]),
            stars=int(p[2]),
            comment=p[3] if len(p) > 3 else "",
        )
        return {
            "handled": True,
            "ok": True,
            "result": res,
            "reply": f"⭐ রেটিং ({p[2]}/5) সফলভাবে সংরক্ষিত হয়েছে! নতুন ট্রাস্ট স্কোর: {res['target_trust']['trust_score']}/100",
        }

    async def _cmd_vote(self, actor_id: int, args: str) -> dict[str, Any]:
        # /vote <NP-XXXX> <release|refund|partial> <reason>
        p = args.split(None, 2)
        if len(p) < 3:
            raise EscrowValidationError("ব্যবহার: `/vote <NP-XXXX> <release|refund> <কারণ>`")
        res = await self.esc.cast_dispute_vote(
            deal_id=p[0], voter_id=actor_id, decision=p[1], reason=p[2]
        )
        if res.get("resolved"):
            return {
                "handled": True,
                "ok": True,
                "result": res,
                "reply": f"⚖️ Dispute {p[0].upper()} নিষ্পত্তি হয়েছে ({res['decision']})।",
            }
        return {
            "handled": True,
            "ok": True,
            "result": res,
            "reply": f"🗳️ ভোট গৃহীত হয়েছে ({res['votes_for_decision']}/{res['votes_needed']})।",
        }

    async def _cmd_rules(self, chat_id: int) -> dict[str, Any]:
        settings = await self.mod.get_group_settings(chat_id)
        txt = settings.get("rules_text")
        return {
            "handled": True,
            "ok": True,
            "reply": f"📜 গ্রুপের নিয়মাবলি:\n{txt}" if txt else "এই গ্রুপের জন্য এখনো কোনো Rules সেট করা হয়নি।",
        }

    async def _cmd_lock(self, chat_id: int, actor_id: int, args: str) -> dict[str, Any]:
        p = args.lower().split()
        if len(p) < 2 or p[0] not in ("link", "forward", "captcha", "antiflood") or p[1] not in ("on", "off"):
            raise EscrowValidationError("ব্যবহার: `/lock <link|forward|captcha|antiflood> <on|off>`")
        key_map = {
            "link": "link_lock",
            "forward": "forward_lock",
            "captcha": "captcha_enabled",
            "antiflood": "antiflood_enabled",
        }
        val = p[1] == "on"
        await self.mod.update_group_settings(group_chat_id=chat_id, actor_id=actor_id, **{key_map[p[0]]: val})
        return {"handled": True, "ok": True, "reply": f"🔒 `{p[0]}` এখন {'চালু (ON)' if val else 'বন্ধ (OFF)'} করা হয়েছে।"}
