from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from escrow_service import (
    EscrowPermissionError,
    EscrowService,
    EscrowValidationError,
)
from escrow_store import InMemoryEscrowStore
from group_moderation import GroupModerationService

OWNER_ID = 1000
ADMIN_1 = 2001
ADMIN_2 = 2002
BUYER_ID = 3001
SELLER_ID = 3002
SCAMMER_ID = 4001
GROUP_ID = -100999888777


class TestEscrowAndModerationPhase1(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.store = InMemoryEscrowStore()
        self.mod = GroupModerationService(self.store, owner_ids=[OWNER_ID])
        self.esc = EscrowService(
            self.store,
            owner_ids=[OWNER_ID],
            scammer_checker=self.mod.check_scammer,
            offer_timeout_minutes=5,
            default_fee_percent=2.0,
        )
        # Register 2 online admins
        await self.esc.register_admin(
            owner_id=OWNER_ID,
            telegram_user_id=ADMIN_1,
            username="admin_one",
            display_name="Rahim Escrow",
            bkash_number="01711111111",
            nagad_number="01811111111",
            max_active_deals=3,
            max_deal_amount=50000,
            fee_share_percent=50.0,
            status="online",
        )
        await self.esc.register_admin(
            owner_id=OWNER_ID,
            telegram_user_id=ADMIN_2,
            username="admin_two",
            display_name="Karim Escrow",
            bkash_number="01722222222",
            max_active_deals=3,
            max_deal_amount=50000,
            fee_share_percent=60.0,
            status="online",
        )

    async def test_owner_only_tools_strictly_blocked_for_non_owners(self) -> None:
        # 1. Non-owner cannot register an admin
        with self.assertRaises(EscrowPermissionError):
            await self.esc.register_admin(
                owner_id=ADMIN_1,
                telegram_user_id=9999,
                bkash_number="01799999999",
            )

        # 2. Admin requests wallet change -> non-owner CANNOT approve it
        await self.esc.request_wallet_change(admin_id=ADMIN_1, bkash_number="01733333333")
        with self.assertRaises(EscrowPermissionError):
            await self.esc.review_wallet_change(owner_id=ADMIN_1, admin_id=ADMIN_1, approve=True)
        with self.assertRaises(EscrowPermissionError):
            await self.esc.review_wallet_change(owner_id=BUYER_ID, admin_id=ADMIN_1, approve=True)

        # Owner approves wallet change -> succeeds
        approved = await self.esc.review_wallet_change(owner_id=OWNER_ID, admin_id=ADMIN_1, approve=True)
        self.assertEqual(approved["bkash_number"], "01733333333")
        self.assertIsNone(approved["pending_wallet_change"])

        # 3. Non-owner cannot view Owner Summary across all admins
        with self.assertRaises(EscrowPermissionError):
            await self.esc.get_owner_summary(owner_id=ADMIN_1)

        # 4. Non-owner cannot unban a banned user
        await self.mod.ban_user(
            group_chat_id=GROUP_ID,
            target_user_id=SCAMMER_ID,
            reason="Scam attempt",
            evidence="Chat log #1",
            banned_by=ADMIN_1,
        )
        with self.assertRaises(EscrowPermissionError):
            await self.mod.unban_user(group_chat_id=GROUP_ID, target_user_id=SCAMMER_ID, owner_id=ADMIN_1)
        res_unban = await self.mod.unban_user(group_chat_id=GROUP_ID, target_user_id=SCAMMER_ID, owner_id=OWNER_ID)
        self.assertTrue(res_unban["ok"])

        # 5. Non-owner cannot remove a scammer entry
        scam_row = await self.mod.add_scammer(
            actor_id=ADMIN_1,
            telegram_user_id=SCAMMER_ID,
            usernames=["fake_seller"],
            wallet_numbers=["01955555555"],
            scam_pattern="Fake TrxID",
            evidence="Proof #1",
        )
        with self.assertRaises(EscrowPermissionError):
            await self.mod.remove_scammer(scammer_id=scam_row["id"], owner_id=ADMIN_1)
        res_rm = await self.mod.remove_scammer(scammer_id=scam_row["id"], owner_id=OWNER_ID)
        self.assertTrue(res_rm["ok"])

    async def test_full_deal_lifecycle_and_ledger_accounting(self) -> None:
        # 1. Create deal -> round-robin assigns ADMIN_1
        created = await self.esc.create_deal(
            group_chat_id=GROUP_ID,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description="Pubg UC 8100",
            amount=10000.0,
        )
        self.assertTrue(created["ok"])
        deal = created["deal"]
        did = deal["id"]
        self.assertTrue(did.startswith("NP-"))
        self.assertEqual(deal["status"], "admin_assigned")
        self.assertEqual(deal["assigned_admin_id"], ADMIN_1)
        self.assertEqual(deal["fee_amount"], 200.0)
        self.assertEqual(deal["seller_payout"], 9800.0)

        # 2. Assigned admin accepts -> buyer sees ONLY assigned admin's wallet
        acc = await self.esc.respond_to_deal_offer(deal_id=did, admin_id=ADMIN_1, accept=True)
        self.assertEqual(acc["deal"]["status"], "awaiting_payment")
        self.assertEqual(acc["payment_instructions"]["bkash_number"], "01711111111")
        self.assertEqual(acc["payment_instructions"]["reference"], did)

        # 3. Screenshot-only proof MUST be rejected
        with self.assertRaises(EscrowValidationError):
            await self.esc.submit_buyer_payment(
                deal_id=did,
                buyer_id=BUYER_ID,
                payment_method="bkash",
                trx_id="",
                has_screenshot_only=True,
            )

        # 4. Buyer submits valid TrxID -> payment_submitted
        sub = await self.esc.submit_buyer_payment(
            deal_id=did,
            buyer_id=BUYER_ID,
            payment_method="bkash",
            trx_id="BKASH9988AA",
        )
        self.assertEqual(sub["deal"]["status"], "payment_submitted")
        self.assertEqual(sub["notify_admin_id"], ADMIN_1)

        # 5. Another admin CANNOT approve ADMIN_1's deal
        with self.assertRaises(EscrowPermissionError):
            await self.esc.admin_review_payment(deal_id=did, admin_id=ADMIN_2, approve=True)

        # 6. Assigned admin approves -> funds now held in hand
        appr = await self.esc.admin_review_payment(deal_id=did, admin_id=ADMIN_1, approve=True)
        self.assertEqual(appr["deal"]["status"], "admin_approved")
        dash_mid = await self.esc.get_admin_dashboard(actor_id=ADMIN_1, admin_id=ADMIN_1)
        self.assertEqual(dash_mid["funds_in_hand"], 10000.0)

        # 7. Seller delivers -> Buyer confirms -> Admin releases with release_trx_id -> completed
        deliv = await self.esc.seller_mark_delivered(deal_id=did, seller_id=SELLER_ID)
        self.assertEqual(deliv["deal"]["status"], "delivered")
        conf = await self.esc.buyer_confirm_delivery(deal_id=did, buyer_id=BUYER_ID)
        self.assertEqual(conf["deal"]["status"], "buyer_confirmed")
        self.assertEqual(conf["seller_payout"], 9800.0)

        rel = await self.esc.admin_release_funds(
            deal_id=did, admin_id=ADMIN_1, release_trx_id="REL7766BB"
        )
        self.assertEqual(rel["deal"]["status"], "completed")

        # 8. Ledger & Owner Summary & Daily Report
        dash_end = await self.esc.get_admin_dashboard(actor_id=ADMIN_1, admin_id=ADMIN_1)
        self.assertEqual(dash_end["completed_deals"], 1)
        self.assertEqual(dash_end["total_volume"], 10000.0)
        self.assertEqual(dash_end["fee_earned"], 100.0)  # 50% of 200
        self.assertEqual(dash_end["funds_in_hand"], 0.0)

        owner_sum = await self.esc.get_owner_summary(owner_id=OWNER_ID)
        self.assertEqual(owner_sum["completed_deals"], 1)
        self.assertEqual(owner_sum["total_owner_fee_share"], 100.0)

        daily = await self.esc.get_daily_report(actor_id=OWNER_ID)
        self.assertEqual(daily["deals_completed"], 1)

        # 9. Duplicate TrxID in a second deal MUST be blocked!
        d2 = await self.esc.create_deal(
            group_chat_id=GROUP_ID,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description="Second Item",
            amount=5000.0,
        )
        did2 = d2["deal"]["id"]
        aid2 = d2["deal"]["assigned_admin_id"]
        await self.esc.respond_to_deal_offer(deal_id=did2, admin_id=aid2, accept=True)
        with self.assertRaises(EscrowValidationError):
            await self.esc.submit_buyer_payment(
                deal_id=did2,
                buyer_id=BUYER_ID,
                payment_method="bkash",
                trx_id="bkash9988aa",  # case-insensitive replay attempt
            )

    async def test_admin_decline_and_timeout_reassignment(self) -> None:
        res = await self.esc.create_deal(
            group_chat_id=GROUP_ID,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description="Game Account",
            amount=3000.0,
            preferred_admin_id=ADMIN_1,
        )
        did = res["deal"]["id"]
        self.assertEqual(res["deal"]["assigned_admin_id"], ADMIN_1)

        # ADMIN_1 declines -> auto-reassigns to ADMIN_2
        dec = await self.esc.respond_to_deal_offer(deal_id=did, admin_id=ADMIN_1, accept=False)
        self.assertEqual(dec["action"], "reassigned")
        self.assertEqual(dec["deal"]["assigned_admin_id"], ADMIN_2)

        # Simulate timeout on ADMIN_2 -> no more admins left -> expired
        future_now = datetime.now(timezone.utc) + timedelta(minutes=10)
        expired_items = await self.esc.check_expired_admin_offers(now=future_now)
        self.assertEqual(len(expired_items), 1)
        self.assertEqual(expired_items[0]["action"], "expired")
        self.assertEqual(expired_items[0]["deal"]["status"], "expired")

    async def test_scammer_screening_halts_deal(self) -> None:
        await self.mod.add_scammer(
            actor_id=ADMIN_1,
            telegram_user_id=SCAMMER_ID,
            usernames=["bad_trader"],
            wallet_numbers=["01988888888"],
            scam_pattern="Fake escrow",
            evidence="Screenshot #9",
        )
        res = await self.esc.create_deal(
            group_chat_id=GROUP_ID,
            buyer_id=BUYER_ID,
            seller_id=SCAMMER_ID,
            seller_username="bad_trader",
            item_description="Phone",
            amount=8000.0,
        )
        self.assertFalse(res["ok"])
        self.assertTrue(res["scammer_alert"])
        self.assertEqual(res["deal"]["status"], "cancelled")
        self.assertTrue(res["deal"]["scammer_flagged"])

    async def test_escalating_warnings_appeals_mutes_flood_and_fake_admin(self) -> None:
        # 1st warning -> warn
        w1 = await self.mod.issue_warning(
            group_chat_id=GROUP_ID, target_user_id=BUYER_ID, reason="Off-topic", issued_by=ADMIN_1
        )
        self.assertEqual(w1["warning_number"], 1)
        self.assertEqual(w1["punishment"], "warn")

        # 2nd warning -> 1h mute
        w2 = await self.mod.issue_warning(
            group_chat_id=GROUP_ID, target_user_id=BUYER_ID, reason="Spam link", issued_by=ADMIN_1
        )
        self.assertEqual(w2["warning_number"], 2)
        self.assertEqual(w2["punishment"], "mute_1h")
        self.assertIsNotNone(w2["mute"])

        # 3rd warning -> 24h mute
        w3 = await self.mod.issue_warning(
            group_chat_id=GROUP_ID, target_user_id=BUYER_ID, reason="Abuse", issued_by=ADMIN_1
        )
        self.assertEqual(w3["warning_number"], 3)
        self.assertEqual(w3["punishment"], "mute_24h")

        # 4th warning -> 7d mute + Owner ban proposal
        w4 = await self.mod.issue_warning(
            group_chat_id=GROUP_ID, target_user_id=BUYER_ID, reason="Repeated spam", issued_by=ADMIN_1
        )
        self.assertEqual(w4["warning_number"], 4)
        self.assertEqual(w4["punishment"], "mute_7d_ban_proposed")
        self.assertTrue(w4["ban_proposed_to_owner"])

        # Appeal workflow
        await self.mod.submit_warning_appeal(
            warning_id=w1["warning"]["id"], user_id=BUYER_ID, appeal_text="Mistake, sorry!"
        )
        resolved = await self.mod.resolve_warning_appeal(
            warning_id=w1["warning"]["id"], resolver_id=ADMIN_1, approve=True
        )
        self.assertFalse(resolved["warning"]["is_active"])
        self.assertEqual(resolved["warning"]["appeal_status"], "approved")

        # Auto-unmute expired mutes
        unmuted_targets: list[tuple[int, int]] = []

        async def _cb(gid: int, uid: int) -> None:
            unmuted_targets.append((gid, uid))

        future = datetime.now(timezone.utc) + timedelta(days=8)
        unmuted = await self.mod.process_expired_mutes(now=future, unmute_callback=_cb)
        self.assertEqual(len(unmuted), 3)
        self.assertEqual(len(unmuted_targets), 3)

        # Flood / spam detection
        for i in range(4):
            r = self.mod.check_flood_spam(
                group_chat_id=GROUP_ID, user_id=7777, message_text=f"msg {i}", now_ts=100.0 + i
            )
            self.assertFalse(r["is_spam"])
        r5 = self.mod.check_flood_spam(
            group_chat_id=GROUP_ID, user_id=7777, message_text="msg 5", now_ts=104.5
        )
        self.assertTrue(r5["is_spam"])
        self.assertEqual(r5["action"], "delete_and_warn")

        # Fake admin impersonation detection
        admins = await self.store.list_escrow_admins(only_active=True)
        imp = self.mod.check_fake_admin_impersonation(
            user_id=8888,
            display_name="Rahim Escrows",
            username="admin_0ne",
            registered_admins=admins,
        )
        self.assertTrue(imp["is_impersonator"])

        # Real admin is NOT flagged as impersonator
        real_check = self.mod.check_fake_admin_impersonation(
            user_id=ADMIN_1,
            display_name="Rahim Escrow",
            username="admin_one",
            registered_admins=admins,
        )
        self.assertFalse(real_check["is_impersonator"])

        # Audit logs recorded
        logs = await self.store.list_audit_logs(limit=50)
        self.assertGreaterEqual(len(logs), 5)


if __name__ == "__main__":
    unittest.main()
