from __future__ import annotations

import unittest

from context_detector import ContextAwareDetector
from escrow_commands import EscrowSlashCommandRouter
from escrow_service import (
    EscrowPermissionError,
    EscrowService,
    EscrowValidationError,
    calculate_escrow_fee,
    compute_fee_breakdown,
    parse_bd_payment_sms,
)
from escrow_store import InMemoryEscrowStore
from group_moderation import GroupModerationService

OWNER_ID = 1000
ADMIN_1 = 2001
ADMIN_2 = 2002
ADMIN_3 = 2003
BUYER_ID = 3001
SELLER_ID = 3002
RANDOM_USER = 3999
SCAMMER_ID = 4001
GROUP_A = -100111222333
GROUP_B = -100444555666


class TestPhase2EscrowAndGroupSystem(unittest.IsolatedAsyncioTestCase):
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
        self.router = EscrowSlashCommandRouter(escrow_service=self.esc, moderation_service=self.mod)
        self.detector = ContextAwareDetector(store=self.store, cooldown_seconds=120.0)

        # Register 3 online admins: ADMIN_1 has default new-admin small cap (5,000 BDT)
        await self.esc.register_admin(
            owner_id=OWNER_ID,
            telegram_user_id=ADMIN_1,
            username="new_admin",
            display_name="New Admin",
            bkash_number="01711111111",
            nagad_number="01811111111",
            status="online",
        )
        await self.esc.register_admin(
            owner_id=OWNER_ID,
            telegram_user_id=ADMIN_2,
            username="senior_admin_2",
            display_name="Senior Admin Two",
            bkash_number="01722222222",
            max_deal_amount=50000.0,
            status="online",
        )
        await self.esc.register_admin(
            owner_id=OWNER_ID,
            telegram_user_id=ADMIN_3,
            username="senior_admin_3",
            display_name="Senior Admin Three",
            bkash_number="01733333333",
            max_deal_amount=50000.0,
            status="online",
        )

    async def _complete_deal(self, *, amount: float, admin_id: int, trx_prefix: str, fee_payer: str = "seller") -> dict:
        created = await self.esc.create_deal(
            group_chat_id=GROUP_A,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description=f"Item {trx_prefix}",
            amount=amount,
            fee_payer=fee_payer,
            preferred_admin_id=admin_id,
        )
        did = created["deal"]["id"]
        await self.esc.respond_to_deal_offer(deal_id=did, admin_id=admin_id, accept=True)
        await self.esc.submit_buyer_payment(
            deal_id=did, buyer_id=BUYER_ID, payment_method="bkash", trx_id=f"{trx_prefix}PAY1"
        )
        expected = created["deal"]["buyer_total_payable"]
        await self.esc.admin_review_payment(
            deal_id=did, admin_id=admin_id, approve=True, received_amount=expected
        )
        await self.esc.seller_mark_delivered(deal_id=did, seller_id=SELLER_ID)
        await self.esc.buyer_confirm_delivery(deal_id=did, buyer_id=BUYER_ID)
        rel = await self.esc.admin_release_funds(
            deal_id=did, admin_id=admin_id, release_trx_id=f"{trx_prefix}REL1"
        )
        return rel["deal"]

    # 1. Fee Slab + Fee Payer + Ledger
    async def test_fee_slab_fee_payer_and_dashboard_ledger(self) -> None:
        self.assertEqual(calculate_escrow_fee(500), 20.0)
        self.assertEqual(calculate_escrow_fee(1000), 20.0)
        self.assertEqual(calculate_escrow_fee(1500), 30.0)
        self.assertEqual(calculate_escrow_fee(10000), 200.0)

        b_buyer = compute_fee_breakdown(1000, fee_payer="buyer")
        self.assertEqual(b_buyer["fee_amount"], 20.0)
        self.assertEqual(b_buyer["buyer_total_payable"], 1020.0)
        self.assertEqual(b_buyer["seller_payout"], 1000.0)

        b_seller = compute_fee_breakdown(1000, fee_payer="seller")
        self.assertEqual(b_seller["buyer_total_payable"], 1000.0)
        self.assertEqual(b_seller["seller_payout"], 980.0)

        b_split = compute_fee_breakdown(1000, fee_payer="split")
        self.assertEqual(b_split["buyer_fee_amount"], 10.0)
        self.assertEqual(b_split["seller_fee_amount"], 10.0)
        self.assertEqual(b_split["buyer_total_payable"], 1010.0)
        self.assertEqual(b_split["seller_payout"], 990.0)

        await self._complete_deal(amount=1000.0, admin_id=ADMIN_2, trx_prefix="FEE1", fee_payer="buyer")
        dash = await self.esc.get_admin_dashboard(actor_id=ADMIN_2, admin_id=ADMIN_2)
        self.assertEqual(dash["today_deals"], 1)
        self.assertEqual(dash["today_fee_earned"], 10.0)  # 50% of 20 BDT
        self.assertEqual(dash["funds_in_hand"], 0.0)

        owner_sum = await self.esc.get_owner_summary(owner_id=OWNER_ID)
        self.assertEqual(owner_sum["total_fees"], 20.0)
        self.assertEqual(owner_sum["total_owner_fee_share"], 10.0)
        self.assertIn("daily_report", owner_sum)

    # 2. New-Admin Small Limit -> Progressive Limit Growth + Post-Deal Ratings & Trust
    async def test_progressive_admin_limit_trust_and_ratings(self) -> None:
        adm1 = await self.store.get_escrow_admin(ADMIN_1)
        self.assertEqual(adm1["max_deal_amount"], 5000.0)

        # New admin cannot take an 8,000 BDT deal yet
        with self.assertRaises(EscrowValidationError):
            await self.esc.create_deal(
                group_chat_id=GROUP_A,
                buyer_id=BUYER_ID,
                seller_id=SELLER_ID,
                item_description="Big Phone",
                amount=8000.0,
                preferred_admin_id=ADMIN_1,
            )

        # Complete 3 deals under 5,000 BDT -> limit auto-upgrades to 15,000 BDT
        d1 = await self._complete_deal(amount=1000.0, admin_id=ADMIN_1, trx_prefix="PROG1")
        await self._complete_deal(amount=2000.0, admin_id=ADMIN_1, trx_prefix="PROG2")
        await self._complete_deal(amount=3000.0, admin_id=ADMIN_1, trx_prefix="PROG3")

        adm1_after = await self.store.get_escrow_admin(ADMIN_1)
        self.assertEqual(adm1_after["max_deal_amount"], 15000.0)
        self.assertEqual(adm1_after["completed_deals_count"], 3)

        # Rate seller & admin after d1
        r_res = await self.esc.submit_deal_rating(
            deal_id=d1["id"], rater_id=BUYER_ID, target_user_id=SELLER_ID, stars=5, comment="Fast delivery!"
        )
        self.assertTrue(r_res["ok"])
        self.assertGreater(r_res["target_trust"]["trust_score"], 60.0)

        # Duplicate rating blocked
        with self.assertRaises(EscrowValidationError):
            await self.esc.submit_deal_rating(
                deal_id=d1["id"], rater_id=BUYER_ID, target_user_id=SELLER_ID, stars=4
            )

        # Next deal for 8,000 BDT with ADMIN_1 now succeeds AND displays seller's prior rating!
        next_deal = await self.esc.create_deal(
            group_chat_id=GROUP_A,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description="Upgraded Limit Deal",
            amount=8000.0,
            preferred_admin_id=ADMIN_1,
        )
        self.assertTrue(next_deal["ok"])
        self.assertEqual(next_deal["party_trust"]["seller"]["avg_rating"], 5.0)
        self.assertEqual(next_deal["party_trust"]["seller"]["recent_ratings"][0]["comment"], "Fast delivery!")

    # 3. Dispute Voting (Holding Admin Blocked; 2 Other Admins OR Owner Resolves)
    async def test_dispute_voting_blocks_holding_admin_and_resolves_with_two_admins_or_owner(self) -> None:
        c = await self.esc.create_deal(
            group_chat_id=GROUP_A,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description="Disputed Item",
            amount=2000.0,
            preferred_admin_id=ADMIN_1,
        )
        did = c["deal"]["id"]
        await self.esc.respond_to_deal_offer(deal_id=did, admin_id=ADMIN_1, accept=True)
        await self.esc.submit_buyer_payment(deal_id=did, buyer_id=BUYER_ID, payment_method="bkash", trx_id="DISP001AA")
        await self.esc.admin_review_payment(deal_id=did, admin_id=ADMIN_1, approve=True, received_amount=2000.0)
        await self.esc.open_dispute(deal_id=did, actor_id=BUYER_ID, reason="Item not as described")

        # Holding admin (ADMIN_1) CANNOT vote or refund alone!
        with self.assertRaises(EscrowPermissionError):
            await self.esc.cast_dispute_vote(deal_id=did, voter_id=ADMIN_1, decision="refund", reason="Self decide")
        with self.assertRaises(EscrowPermissionError):
            await self.esc.resolve_dispute_refund(deal_id=did, actor_id=ADMIN_1, reason="Self refund")

        # Random non-admin CANNOT vote!
        with self.assertRaises(EscrowPermissionError):
            await self.esc.cast_dispute_vote(deal_id=did, voter_id=RANDOM_USER, decision="refund", reason="Random")

        # 1st independent admin vote -> pending 2nd vote
        v1 = await self.esc.cast_dispute_vote(
            deal_id=did,
            voter_id=ADMIN_2,
            decision="partial",
            reason="50/50 fair split",
            partial_buyer_amount=1000.0,
            partial_seller_amount=1000.0,
        )
        self.assertFalse(v1["resolved"])
        self.assertEqual(v1["votes_for_decision"], 1)

        # 2nd independent admin agrees -> resolved!
        v2 = await self.esc.cast_dispute_vote(
            deal_id=did,
            voter_id=ADMIN_3,
            decision="partial",
            reason="Confirmed 50/50 split",
            partial_buyer_amount=1000.0,
            partial_seller_amount=1000.0,
        )
        self.assertTrue(v2["resolved"])
        self.assertEqual(v2["deal"]["dispute_resolution"], "partial")
        self.assertEqual(v2["deal"]["dispute_buyer_refund"], 1000.0)
        self.assertEqual(v2["deal"]["dispute_seller_payout"], 1000.0)

    # 4. Strengthened Payment Verification (Partial Mismatch + Duplicate TrxID + SMS Suggestion)
    async def test_partial_payment_warning_trx_replay_and_sms_match_suggestion(self) -> None:
        c = await self.esc.create_deal(
            group_chat_id=GROUP_A,
            buyer_id=BUYER_ID,
            seller_id=SELLER_ID,
            item_description="Gaming ID",
            amount=1000.0,
            fee_payer="buyer",  # buyer must pay 1020.0
            preferred_admin_id=ADMIN_2,
        )
        did = c["deal"]["id"]
        await self.esc.respond_to_deal_offer(deal_id=did, admin_id=ADMIN_2, accept=True)
        await self.esc.submit_buyer_payment(
            deal_id=did, buyer_id=BUYER_ID, payment_method="bkash", trx_id="BK991122AA"
        )

        # SMS parser (with Bengali digits & TrxID) suggests match, NEVER auto-approves!
        parsed = parse_bd_payment_sms("bKash: You have received Tk ১,০২০.০০ from 01700000000. TrxID BK991122AA")
        self.assertEqual(parsed["method"], "bkash")
        self.assertEqual(parsed["amount"], 1020.0)
        self.assertEqual(parsed["trx_id"], "BK991122AA")

        sug = await self.esc.suggest_payment_match_from_sms(
            admin_id=ADMIN_2,
            raw_text="bKash: You have received Tk 1,020.00. TrxID BK991122AA",
        )
        self.assertEqual(sug["match_status"], "exact_match")
        self.assertEqual(sug["matched_deal"]["id"], did)
        self.assertTrue(sug["requires_manual_approval"])
        # Still NOT approved automatically!
        still = await self.store.get_deal(did)
        self.assertEqual(still["status"], "payment_submitted")

        # Partial payment mismatch -> marks payment_partial, does NOT approve!
        part = await self.esc.admin_review_payment(
            deal_id=did, admin_id=ADMIN_2, approve=True, received_amount=900.0
        )
        self.assertFalse(part["ok"])
        self.assertEqual(part["action"], "partial_mismatch")
        self.assertEqual(part["shortfall"], 120.0)
        self.assertEqual(part["deal"]["status"], "payment_partial")

        # Exact amount received -> approves cleanly
        appr = await self.esc.admin_review_payment(
            deal_id=did, admin_id=ADMIN_2, approve=True, received_amount=1020.0
        )
        self.assertTrue(appr["ok"])
        self.assertEqual(appr["deal"]["status"], "admin_approved")

    # 5. Slash Commands + Permission Enforcement + Rose Features + Federation Ban Sync
    async def test_slash_commands_permissions_rose_features_and_federation_sync(self) -> None:
        # Non-admin blocked on ALL moderation slash commands
        for cmd in (
            f"/warn {SCAMMER_ID} spam",
            f"/mute {SCAMMER_ID} 30 spam",
            f"/ban {SCAMMER_ID} scam",
            f"/scammer add {SCAMMER_ID} fake",
            "/setrules No scamming",
            "/save price 500 BDT",
            "/filter promo No ads",
            "/lock link on",
            "/purge 5",
        ):
            r = await self.router.execute(chat_id=GROUP_A, actor_id=RANDOM_USER, text=cmd)
            self.assertTrue(r["handled"])
            self.assertFalse(r["ok"], f"Non-admin should be blocked on {cmd}")
            self.assertTrue(r.get("permission_denied"))

        # Admin succeeds on Rose commands & /deal
        r_rules = await self.router.execute(chat_id=GROUP_A, actor_id=ADMIN_1, text="/setrules No inbox deals")
        self.assertTrue(r_rules["ok"])
        r_note = await self.router.execute(chat_id=GROUP_A, actor_id=ADMIN_1, text="/save fee 20tk up to 1000tk")
        self.assertTrue(r_note["ok"])
        self.assertEqual((await self.mod.get_note(group_chat_id=GROUP_A, note_name="#fee"))["content"], "20tk up to 1000tk")

        r_lock = await self.router.execute(chat_id=GROUP_A, actor_id=ADMIN_1, text="/lock link on")
        self.assertTrue(r_lock["ok"])
        lk_user = await self.mod.check_locks(group_chat_id=GROUP_A, user_id=RANDOM_USER, text="join https://t.me/spam")
        self.assertTrue(lk_user["violated"])
        lk_adm = await self.mod.check_locks(group_chat_id=GROUP_A, user_id=ADMIN_1, text="join https://t.me/official")
        self.assertFalse(lk_adm["violated"])

        # Captcha challenge & verify
        ch = await self.mod.create_captcha_challenge(group_chat_id=GROUP_A, user_id=RANDOM_USER)
        wrong = await self.mod.verify_captcha_answer(group_chat_id=GROUP_A, user_id=RANDOM_USER, answer="999")
        self.assertFalse(wrong["verified"])
        right = await self.mod.verify_captcha_answer(
            group_chat_id=GROUP_A, user_id=RANDOM_USER, answer=ch["expected_answer"]
        )
        self.assertTrue(right["verified"])

        # Federation creation is Owner-only; cross-group scammer ban syncs to GROUP_A & GROUP_B
        with self.assertRaises(EscrowPermissionError):
            await self.mod.create_federation(owner_id=ADMIN_1, name="Main Fed")
        fed = await self.mod.create_federation(owner_id=OWNER_ID, name="NexaPilot BD Network")
        await self.mod.link_group_to_federation(owner_id=OWNER_ID, federation_id=fed["id"], group_chat_id=GROUP_A)
        await self.mod.link_group_to_federation(owner_id=OWNER_ID, federation_id=fed["id"], group_chat_id=GROUP_B)

        fban = await self.mod.federation_ban_scammer(
            actor_id=ADMIN_1,
            source_group_id=GROUP_A,
            target_user_id=SCAMMER_ID,
            target_username="bad_scammer",
            reason="Confirmed scammer",
            evidence="Proof #42",
        )
        self.assertEqual(set(fban["synced_group_ids"]), {GROUP_A, GROUP_B})
        self.assertEqual(len(await self.store.list_bans(group_chat_id=GROUP_B, only_active=True)), 1)

    # 6. Context-Aware Text Detection (Negation, Role, Deal State, Cooldown, Audit Log)
    async def test_context_aware_detector_bangla_banglish_and_cooldown(self) -> None:
        # 1. Negation ("inbox-এ ডিল করবেন না") MUST stay silent!
        d_neg = await self.detector.analyze(
            group_chat_id=GROUP_A,
            sender_id=RANDOM_USER,
            sender_role="member",
            text="কেউ inbox-এ ডিল করবেন না, স্ক্যাম হতে পারে",
            now_ts=100.0,
        )
        self.assertFalse(d_neg.should_reply)
        self.assertEqual(d_neg.intent, "inbox_negation_or_warning")

        # 2. Real inbox deal proposal triggers warning + audit log; 2nd within cooldown is suppressed
        d_prop = await self.detector.analyze(
            group_chat_id=GROUP_A,
            sender_id=RANDOM_USER,
            sender_role="member",
            text="bhai inbox aso deal kori",
            now_ts=105.0,
        )
        self.assertTrue(d_prop.should_reply)
        self.assertEqual(d_prop.action, "inbox_deal_warning")

        d_cool = await self.detector.analyze(
            group_chat_id=GROUP_A,
            sender_id=RANDOM_USER,
            sender_role="member",
            text="dm asho deal kori",
            now_ts=120.0,
        )
        self.assertFalse(d_cool.should_reply)
        self.assertTrue(d_cool.cooldown_suppressed)

        # 3. "skip" outside price context -> silent; with price context -> negotiation_skip
        d_skip_no = await self.detector.analyze(
            group_chat_id=GROUP_A, sender_id=RANDOM_USER, sender_role="member", text="skip", recent_messages=["hello"], now_ts=200.0
        )
        self.assertFalse(d_skip_no.should_reply)

        d_skip_yes = await self.detector.analyze(
            group_chat_id=GROUP_A,
            sender_id=RANDOM_USER,
            sender_role="member",
            text="skip bhai",
            recent_messages=["price 1500 taka final"],
            now_ts=205.0,
        )
        self.assertTrue(d_skip_yes.should_reply)
        self.assertEqual(d_skip_yes.action, "negotiation_skip")

        # 4. "ck" from non-buyer -> silent; from buyer of awaiting_payment deal -> requests TrxID & notifies admin (NO auto-approve)
        d_ck_idle = await self.detector.analyze(
            group_chat_id=GROUP_A, sender_id=RANDOM_USER, sender_role="member", text="ck", active_deals=[], now_ts=300.0
        )
        self.assertFalse(d_ck_idle.should_reply)

        active_awaiting = [
            {
                "id": "NP-CK01",
                "buyer_id": BUYER_ID,
                "seller_id": SELLER_ID,
                "assigned_admin_id": ADMIN_2,
                "status": "awaiting_payment",
                "amount": 1000.0,
                "buyer_total_payable": 1020.0,
            }
        ]
        d_ck_buyer = await self.detector.analyze(
            group_chat_id=GROUP_A,
            sender_id=BUYER_ID,
            sender_role="buyer",
            text="চেক করেন",
            active_deals=active_awaiting,
            now_ts=305.0,
        )
        self.assertTrue(d_ck_buyer.should_reply)
        self.assertEqual(d_ck_buyer.action, "payment_check_request")
        self.assertEqual(d_ck_buyer.notify_admin_id, ADMIN_2)
        self.assertFalse(d_ck_buyer.auto_approve)

        # Verify context auto-replies were recorded in audit log with reasons
        ctx_logs = [a for a in self.store.audit_logs if a.get("action") == "context_auto_reply"]
        self.assertGreaterEqual(len(ctx_logs), 3)


if __name__ == "__main__":
    unittest.main()
