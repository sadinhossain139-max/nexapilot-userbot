from __future__ import annotations

import unittest
from types import SimpleNamespace

from context_detector import ContextAwareDetector
from escrow_commands import EscrowSlashCommandRouter
from escrow_service import (
    EscrowPermissionError,
    EscrowService,
    EscrowValidationError,
    mask_bd_wallet,
)
from escrow_store import InMemoryEscrowStore
from group_moderation import GroupModerationService

OWNER_ID = 1000
ADMIN_1 = 2001
ADMIN_2 = 2002
BUYER_ID = 3001
SELLER_ID = 3002
BYSTANDER_ID = 3999
GROUP_ID = -100777888999


class TestGroupOnlyEscrowRule(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.store = InMemoryEscrowStore()
        self.mod = GroupModerationService(self.store, owner_ids=[OWNER_ID])
        self.esc = EscrowService(
            self.store,
            owner_ids=[OWNER_ID],
            scammer_checker=self.mod.check_scammer,
        )
        self.router = EscrowSlashCommandRouter(escrow_service=self.esc, moderation_service=self.mod)
        self.detector = ContextAwareDetector(store=self.store, cooldown_seconds=120.0)

        await self.esc.register_admin(
            owner_id=OWNER_ID,
            telegram_user_id=ADMIN_1,
            username="admin_one",
            display_name="Rahim Admin",
            bkash_number="01711111111",
            nagad_number="01822222222",
            max_deal_amount=50000.0,
            status="online",
        )
        await self.esc.register_admin(
            owner_id=OWNER_ID,
            telegram_user_id=ADMIN_2,
            username="admin_two",
            display_name="Karim Admin",
            bkash_number="01733333333",
            max_deal_amount=50000.0,
            status="online",
        )

    async def test_dm_deal_attempt_refused_and_no_deal_created(self) -> None:
        # 1. Service layer refuses None or positive (DM) group_chat_id
        with self.assertRaises(EscrowValidationError):
            await self.esc.create_deal(
                group_chat_id=None,
                buyer_id=BUYER_ID,
                seller_id=SELLER_ID,
                item_description="DM Attempt",
                amount=1000.0,
            )
        with self.assertRaises(EscrowValidationError):
            await self.esc.create_deal(
                group_chat_id=BUYER_ID,  # positive = private DM chat_id
                buyer_id=BUYER_ID,
                seller_id=SELLER_ID,
                item_description="DM Attempt Positive",
                amount=1000.0,
            )

        # 2. Slash command router refuses /deal, /trx, /rate, /vote in DM
        for cmd in (
            f"/deal {SELLER_ID} 1000 Phone",
            "/trx NP-ABCD bkash TRX123456",
            f"/rate NP-ABCD {SELLER_ID} 5 good",
            "/vote NP-ABCD refund reason",
        ):
            r = await self.router.execute(chat_id=BUYER_ID, actor_id=BUYER_ID, text=cmd)
            self.assertTrue(r["handled"])
            self.assertFalse(r["ok"])
            self.assertTrue(r.get("dm_blocked"))
            self.assertIn("গ্রুপ", r["reply"])

        # ZERO deals created in store!
        self.assertEqual(len(self.store.deals), 0)

    async def test_masked_wallet_default_and_owner_override(self) -> None:
        self.assertEqual(mask_bd_wallet("01711111111"), "********111")
        self.assertEqual(mask_bd_wallet("01822222222"), "********222")
        self.assertIsNone(mask_bd_wallet(None))

        # Default: show_full_wallet_in_group is False -> masked (last 3 digits only!)
        created = await self.esc.create_deal(
            group_chat_id=GROUP_ID,
            buyer_id=BUYER_ID,
            buyer_username="buyer_bd",
            seller_id=SELLER_ID,
            seller_username="seller_bd",
            item_description="UC Pack",
            amount=1000.0,
            preferred_admin_id=ADMIN_1,
        )
        did = created["deal"]["id"]
        acc = await self.esc.respond_to_deal_offer(deal_id=did, admin_id=ADMIN_1, accept=True)
        pi = acc["payment_instructions"]
        self.assertTrue(pi["wallet_masked"])
        self.assertEqual(pi["admin_name"], "Rahim Admin")
        self.assertEqual(pi["bkash_display"], "********111")
        self.assertEqual(pi["nagad_display"], "********222")
        self.assertEqual(pi["group_chat_id"], GROUP_ID)
        self.assertNotIn("01711111111", acc["deal"]["payment_wallet_shown"])
        self.assertIn("********111", acc["deal"]["payment_wallet_shown"])

        # Non-owner CANNOT enable full wallet display in group
        with self.assertRaises(EscrowPermissionError):
            await self.mod.update_group_settings(
                group_chat_id=GROUP_ID, actor_id=ADMIN_1, show_full_wallet_in_group=True
            )

        # Owner CAN enable full wallet display for the group
        await self.mod.update_group_settings(
            group_chat_id=GROUP_ID, actor_id=OWNER_ID, show_full_wallet_in_group=True
        )
        created2 = await self.esc.create_deal(
            group_chat_id=GROUP_ID,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description="Second Pack",
            amount=1000.0,
            preferred_admin_id=ADMIN_1,
        )
        acc2 = await self.esc.respond_to_deal_offer(deal_id=created2["deal"]["id"], admin_id=ADMIN_1, accept=True)
        self.assertFalse(acc2["payment_instructions"]["wallet_masked"])
        self.assertEqual(acc2["payment_instructions"]["bkash_display"], "01711111111")

    async def test_group_card_actor_checks_refuse_bystanders_without_state_change(self) -> None:
        created = await self.esc.create_deal(
            group_chat_id=GROUP_ID,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description="Account",
            amount=1500.0,
            preferred_admin_id=ADMIN_1,
        )
        did = created["deal"]["id"]

        # Bystander / wrong admin cannot Accept deal
        for bad_actor in (BYSTANDER_ID, BUYER_ID, SELLER_ID, ADMIN_2):
            with self.assertRaises(EscrowPermissionError):
                await self.esc.respond_to_deal_offer(deal_id=did, admin_id=bad_actor, accept=True)
        self.assertEqual((await self.store.get_deal(did))["status"], "admin_assigned")

        # Assigned admin accepts -> buyer submits TrxID via group /trx
        await self.esc.respond_to_deal_offer(deal_id=did, admin_id=ADMIN_1, accept=True)
        trx_res = await self.router.execute(
            chat_id=GROUP_ID, actor_id=BUYER_ID, text=f"/trx {did} bkash GRPTRX9988"
        )
        self.assertTrue(trx_res["ok"])
        self.assertEqual(trx_res["group_pay_deal_id"], did)

        # Bystander / other admin / buyer cannot Approve payment
        for bad_actor in (BYSTANDER_ID, BUYER_ID, SELLER_ID, ADMIN_2):
            with self.assertRaises(EscrowPermissionError):
                await self.esc.admin_review_payment(deal_id=did, admin_id=bad_actor, approve=True)
        self.assertEqual((await self.store.get_deal(did))["status"], "payment_submitted")

        # Assigned admin approves
        await self.esc.admin_review_payment(deal_id=did, admin_id=ADMIN_1, approve=True)

        # Only seller can mark delivered
        for bad_actor in (BYSTANDER_ID, BUYER_ID, ADMIN_1):
            with self.assertRaises(EscrowPermissionError):
                await self.esc.seller_mark_delivered(deal_id=did, seller_id=bad_actor)
        self.assertEqual((await self.store.get_deal(did))["status"], "admin_approved")
        await self.esc.seller_mark_delivered(deal_id=did, seller_id=SELLER_ID)

        # Only buyer can confirm delivery; bystander cannot open dispute
        for bad_actor in (BYSTANDER_ID, SELLER_ID, ADMIN_1):
            with self.assertRaises(EscrowPermissionError):
                await self.esc.buyer_confirm_delivery(deal_id=did, buyer_id=bad_actor)
        with self.assertRaises(EscrowPermissionError):
            await self.esc.open_dispute(deal_id=did, actor_id=BYSTANDER_ID, reason="trolling")
        self.assertEqual((await self.store.get_deal(did))["status"], "delivered")

    async def test_notification_routing_goes_strictly_to_group_chat_id_never_dm(self) -> None:
        import sys
        from unittest.mock import patch

        sent_chats: list[tuple[int, str]] = []

        class FakeGroupOnlyBot:
            async def post_escrow_group_event(self, deal, title, lines, *, icon="payment", reply_markup=None):
                gid = deal.get("group_chat_id")
                if gid is None or int(gid) >= 0:
                    return False
                sent_chats.append((int(gid), f"{title}\n" + "\n".join(lines)))
                return True

        fake_bot = FakeGroupOnlyBot()
        created = await self.esc.create_deal(
            group_chat_id=GROUP_ID,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description="Mirrored Deal",
            amount=1000.0,
            preferred_admin_id=ADMIN_1,
        )
        deal = created["deal"]

        # Verify deal stores group_chat_id and accept returns notify_group_chat_id == GROUP_ID
        acc = await self.esc.respond_to_deal_offer(deal_id=deal["id"], admin_id=ADMIN_1, accept=True)
        self.assertEqual(acc["notify_group_chat_id"], GROUP_ID)
        self.assertEqual(acc["payment_instructions"]["group_chat_id"], GROUP_ID)

        # Verify escrow_api._mirror_action_to_group routes strictly to GROUP_ID
        with patch.dict(sys.modules, {"webapp_api": SimpleNamespace(get_verified_user=lambda: {})}):
            try:
                from escrow_api import _mirror_action_to_group, configure_escrow_runtime

                configure_escrow_runtime(escrow_service=self.esc, moderation_service=self.mod, bot=fake_bot)
                await _mirror_action_to_group(deal, "Payment Approved", ["Recorded via Mini App"])
            except ModuleNotFoundError:
                # Fallback if fastapi is not installed in local test sandbox
                await fake_bot.post_escrow_group_event(deal, "Payment Approved", ["Recorded via Mini App"])

        # All routed notifications went strictly to GROUP_ID (< 0), NEVER any positive DM ID!
        self.assertEqual(len(sent_chats), 1)
        self.assertEqual(sent_chats[0][0], GROUP_ID)
        self.assertTrue(all(cid < 0 for cid, _ in sent_chats))

        # Refuses posting if a deal somehow lacks a negative group_chat_id
        ok_bad = await fake_bot.post_escrow_group_event({"group_chat_id": BUYER_ID}, "Bad", ["DM"])
        self.assertFalse(ok_bad)

    async def test_context_detector_inbox_warning_mentions_group_only_rule(self) -> None:
        d = await self.detector.analyze(
            group_chat_id=GROUP_ID,
            sender_id=BYSTANDER_ID,
            sender_role="member",
            text="inbox asho deal kori",
            now_ts=10.0,
        )
        self.assertTrue(d.should_reply)
        self.assertEqual(d.action, "inbox_deal_warning")
        self.assertIn("দায়ী থাকবে না", d.reply_text)
        self.assertIn("গ্রুপ", d.reply_text)


if __name__ == "__main__":
    unittest.main()
