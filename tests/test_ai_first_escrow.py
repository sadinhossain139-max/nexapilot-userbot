from __future__ import annotations

import unittest
from typing import Any

from escrow_ai_coordinator import (
    GROUP_ANONYMOUS_BOT_ID,
    EscrowAICoordinator,
    GroupMessageContext,
    ResolvedMember,
    detect_deal_intent,
)
from escrow_commands import EscrowSlashCommandRouter
from escrow_service import EscrowPermissionError, EscrowService
from escrow_store import InMemoryEscrowStore
from group_moderation import GroupModerationService

OWNER_ID = 1000
ADMIN_1 = 2001
BUYER_ID = 3001
SELLER_ID = 3002
BYSTANDER_ID = 3999
SCAMMER_ID = 4001
GROUP_ID = -100555666777


class MockGroqProxyPool:
    def __init__(self, reply_text: str | None = None, should_fail: bool = False) -> None:
        self.reply_text = reply_text
        self.should_fail = should_fail
        self.calls = 0

    async def chat_completion(self, *, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        if self.should_fail:
            raise RuntimeError("Proxy timeout")
        return {"choices": [{"message": {"content": self.reply_text or ""}}]}


class TestAIFirstEscrow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.store = InMemoryEscrowStore()
        self.mod = GroupModerationService(self.store, owner_ids=[OWNER_ID])
        self.esc = EscrowService(
            self.store,
            owner_ids=[OWNER_ID],
            scammer_checker=self.mod.check_scammer,
        )
        self.group_members: dict[str, ResolvedMember] = {
            "buyer_bd": ResolvedMember(user_id=BUYER_ID, username="buyer_bd", display_name="Nabil", is_member=True),
            "seller_bd": ResolvedMember(user_id=SELLER_ID, username="seller_bd", display_name="Sadia", is_member=True),
            "bad_scammer": ResolvedMember(user_id=SCAMMER_ID, username="bad_scammer", display_name="Bad", is_member=True),
            "outsider_user": ResolvedMember(user_id=9876, username="outsider_user", display_name="Out", is_member=False),
        }

        async def _resolver(gid: int, uname: str) -> ResolvedMember | None:
            if gid != GROUP_ID:
                return None
            return self.group_members.get(uname.lower())

        self.coordinator = EscrowAICoordinator(
            escrow_service=self.esc,
            moderation_service=self.mod,
            member_resolver=_resolver,
            anonymous_warn_cooldown_sec=60.0,
        )
        self.router = EscrowSlashCommandRouter(
            escrow_service=self.esc,
            moderation_service=self.mod,
            ai_coordinator=self.coordinator,
        )

        await self.esc.register_admin(
            owner_id=OWNER_ID,
            telegram_user_id=ADMIN_1,
            username="admin_one",
            display_name="Rahim Admin",
            bkash_number="01711111111",
            max_deal_amount=50000.0,
            status="online",
        )

    # 1. Intent Positives & Negatives (Keyword-only MUST NOT trigger!)
    def test_intent_positives_and_keyword_only_negatives(self) -> None:
        positives = [
            "ami deal korbo",
            "আমি ডিল করব",
            "ei item ta kinbo, admin dorkar",
            "@seller_bd theke 1500 takay uc kinbo, escrow lagbe",
            "want to buy this, need admin for deal",
        ]
        for txt in positives:
            res = detect_deal_intent(GroupMessageContext(group_chat_id=GROUP_ID, sender_id=BUYER_ID, text=txt))
            self.assertTrue(res.is_deal_intent, f"Expected deal intent for: {txt}")
            self.assertGreaterEqual(res.confidence, 0.70)

        negatives = [
            "good deal!",
            "deal bhalo chilo",
            "admin kemon aso?",
            "ami kal kinbo na",
            "আমি ডিল করব না",
            "escrow ki jinish?",
            "bhai inbox-e deal korben na",
            "hello everyone",
            "nice deal bro",
        ]
        for txt in negatives:
            res = detect_deal_intent(GroupMessageContext(group_chat_id=GROUP_ID, sender_id=BUYER_ID, text=txt))
            self.assertFalse(res.is_deal_intent, f"Keyword-only / non-intent MUST NOT trigger for: {txt}")

    # 2. Confirm-Before-Create + Actor Check on Confirm/Cancel Buttons
    async def test_confirm_before_create_and_actor_checks(self) -> None:
        ctx = GroupMessageContext(
            group_chat_id=GROUP_ID,
            sender_id=BUYER_ID,
            sender_username="buyer_bd",
            text="@seller_bd theke 1500 takay Pubg UC kinbo, admin dorkar",
        )
        res = await self.coordinator.handle_group_message(ctx)
        self.assertTrue(res["handled"])
        self.assertEqual(res["action"], "confirm_proposal")
        # NO real deal created yet before confirmation!
        self.assertEqual(len(self.store.deals), 0)

        btn_texts = [b["text"] for b in res["buttons"]]
        self.assertIn("হ্যাঁ, ডিল শুরু করো", btn_texts)
        self.assertIn("না", btn_texts)
        self.assertIn("1500", res["reply_text"])
        self.assertIn("30", res["reply_text"])  # 2% of 1500 = 30 BDT

        pid = res["proposal"]["id"]
        # Bystander CANNOT confirm or cancel
        with self.assertRaises(EscrowPermissionError):
            await self.coordinator.confirm_proposal(proposal_id=pid, actor_id=BYSTANDER_ID)
        with self.assertRaises(EscrowPermissionError):
            await self.coordinator.cancel_proposal(proposal_id=pid, actor_id=BYSTANDER_ID)
        self.assertEqual(len(self.store.deals), 0)

        # Buyer confirms -> real deal created!
        conf = await self.coordinator.confirm_proposal(proposal_id=pid, actor_id=BUYER_ID)
        self.assertTrue(conf["ok"])
        self.assertEqual(len(self.store.deals), 1)
        self.assertEqual(conf["deal"]["seller_id"], SELLER_ID)
        self.assertEqual(conf["deal"]["amount"], 1500.0)
        self.assertEqual(conf["deal"]["fee_amount"], 30.0)

    # 3. Seller Inference (Reply & Recent Sale) + NEVER Ask Numeric User IDs
    async def test_seller_inference_and_never_asks_numeric_ids(self) -> None:
        # A. Unclear seller ("ami deal korbo") -> asks ONE short clarifying question, NEVER numeric ID
        amb = await self.coordinator.handle_group_message(
            GroupMessageContext(group_chat_id=GROUP_ID, sender_id=BUYER_ID, sender_username="buyer_bd", text="ami deal korbo")
        )
        self.assertTrue(amb["handled"])
        self.assertEqual(amb["action"], "clarify")
        self.assertNotIn("seller_id", amb["reply_text"].lower())
        self.assertNotIn("numeric", amb["reply_text"].lower())
        self.assertIn("Reply", amb["reply_text"])

        # B. Reply to seller's sale post -> infers seller, item, and amount automatically!
        rep = await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=BUYER_ID,
                sender_username="buyer_bd",
                text="ei item ta kinbo, admin dorkar",
                reply_to_user_id=SELLER_ID,
                reply_to_username="seller_bd",
                reply_to_text="Free Fire Diamond 1000 taka sell",
            )
        )
        self.assertEqual(rep["action"], "confirm_proposal")
        self.assertEqual(rep["proposal"]["seller_id"], SELLER_ID)
        self.assertEqual(rep["proposal"]["amount"], 1000.0)
        self.assertEqual(rep["proposal"]["fee_amount"], 20.0)  # <= 1000 flat 20 BDT

        # C. Recent sale post in group conversation -> infers seller & amount without reply!
        conv = await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=BUYER_ID,
                sender_username="buyer_bd",
                text="আমি ডিল করব",
                recent_messages=[
                    {"user_id": SELLER_ID, "username": "seller_bd", "text": "Netflix 1 month 500 taka sell"}
                ],
            )
        )
        self.assertEqual(conv["action"], "confirm_proposal")
        self.assertEqual(conv["proposal"]["seller_id"], SELLER_ID)
        self.assertEqual(conv["proposal"]["amount"], 500.0)

    # 4. Anonymous Admin Blocked (AI Flow + Escrow/Moderation Commands, Rate-Limited, Audit Logged, Zero State Change)
    async def test_anonymous_admin_blocked_with_rate_limited_warning_and_audit(self) -> None:
        # 1st attempt: anonymous admin tries /warn -> blocked + Bengali warning posted
        r1 = await self.router.execute(
            chat_id=GROUP_ID,
            actor_id=GROUP_ANONYMOUS_BOT_ID,
            actor_username="GroupAnonymousBot",
            sender_chat_id=GROUP_ID,
            text=f"/warn {BYSTANDER_ID} spam",
        )
        self.assertTrue(r1["handled"])
        self.assertFalse(r1["ok"])
        self.assertTrue(r1.get("anonymous_blocked"))
        self.assertIn("Anonymous Admin", r1["reply"])
        self.assertEqual(len(self.store.warnings), 0)  # ZERO state change!

        # 2nd immediate attempt: anonymous admin tries /deal -> blocked, rate-limited (empty warning), ZERO deals!
        r2 = await self.router.execute(
            chat_id=GROUP_ID,
            actor_id=None,
            sender_chat_id=GROUP_ID,
            text="/deal @seller_bd 1000 UC",
        )
        self.assertTrue(r2["anonymous_blocked"])
        self.assertEqual(r2["reply"], "")  # rate-limited within 60s
        self.assertEqual(len(self.store.deals), 0)

        anon_logs = [a for a in self.store.audit_logs if a.get("action") == "anonymous_admin_blocked"]
        self.assertEqual(len(anon_logs), 2)

    # 5. /deal @username (Known, Unknown, Self, Scammer) + Reply & Numeric Regression
    async def test_slash_deal_username_resolution_and_regressions(self) -> None:
        # Register scammer
        await self.mod.add_scammer(
            actor_id=ADMIN_1,
            telegram_user_id=SCAMMER_ID,
            usernames=["bad_scammer"],
            scam_pattern="Fake seller",
        )

        # A. Known group member @seller_bd -> succeeds
        ok_u = await self.router.execute(
            chat_id=GROUP_ID, actor_id=BUYER_ID, actor_username="buyer_bd", text="/deal @seller_bd 1000 buyer UC Pack"
        )
        self.assertTrue(ok_u["ok"])
        self.assertEqual(ok_u["result"]["deal"]["seller_id"], SELLER_ID)
        self.assertEqual(ok_u["result"]["deal"]["buyer_total_payable"], 1020.0)

        # B. Unknown username -> Bengali fallback asking to reply (NEVER guesses!)
        unk = await self.router.execute(
            chat_id=GROUP_ID, actor_id=BUYER_ID, text="/deal @unknown_ghost 1000 UC"
        )
        self.assertFalse(unk["ok"])
        self.assertIn("Reply", unk["reply"])

        # C. Non-member username -> refused!
        out = await self.router.execute(
            chat_id=GROUP_ID, actor_id=BUYER_ID, text="/deal @outsider_user 1000 UC"
        )
        self.assertFalse(out["ok"])

        # D. Self-deal @buyer_bd -> refused!
        self_d = await self.router.execute(
            chat_id=GROUP_ID, actor_id=BUYER_ID, text="/deal @buyer_bd 1000 UC"
        )
        self.assertFalse(self_d["ok"])

        # E. Scammer @bad_scammer -> halted!
        scam_d = await self.router.execute(
            chat_id=GROUP_ID, actor_id=BUYER_ID, text="/deal @bad_scammer 1000 UC"
        )
        self.assertFalse(scam_d["ok"])
        self.assertTrue(scam_d.get("scammer_alert"))

        # F. Regression: Reply-to-message still works
        rep_d = await self.router.execute(
            chat_id=GROUP_ID,
            actor_id=BUYER_ID,
            text="/deal 1200 Game Pass",
            reply_to_user_id=SELLER_ID,
            reply_to_username="seller_bd",
        )
        self.assertTrue(rep_d["ok"])
        self.assertEqual(rep_d["result"]["deal"]["seller_id"], SELLER_ID)

        # G. Regression: Numeric seller_id still works
        num_d = await self.router.execute(
            chat_id=GROUP_ID, actor_id=BUYER_ID, text=f"/deal {SELLER_ID} 1500 Keyboard"
        )
        self.assertTrue(num_d["ok"])
        self.assertEqual(num_d["result"]["deal"]["seller_id"], SELLER_ID)

    # 6. AI-Composed Reply via Groq Proxy + Fact Guardrail + DM Refusal
    async def test_ai_composed_reply_fact_guardrail_and_dm_refusal(self) -> None:
        # Good Groq reply containing exact system tokens -> used
        good_proxy = MockGroqProxyPool("🤝 @buyer_bd ও @seller_bd: 1500 টাকার ডিল, ফি 30 টাকা। শুরু করতে নিচে ক্লিক করুন।")
        self.coordinator.proxy_pool = good_proxy
        r_good = await self.coordinator.compose_ai_reply(
            event_kind="deal_proposal_confirm",
            facts={"amount_bdt": "1500", "fee_bdt": "30"},
            fallback_text="FALLBACK_TEXT",
            required_tokens=["1500", "30"],
        )
        self.assertIn("1500 টাকার ডিল", r_good)
        self.assertEqual(good_proxy.calls, 1)

        # Bad Groq reply inventing wrong numbers -> rejected, falls back to exact template!
        bad_proxy = MockGroqProxyPool("ডিল তৈরি হয়েছে, দাম ৯৯৯৯ টাকা!")
        self.coordinator.proxy_pool = bad_proxy
        r_bad = await self.coordinator.compose_ai_reply(
            event_kind="deal_proposal_confirm",
            facts={"amount_bdt": "1500", "fee_bdt": "30"},
            fallback_text="FALLBACK_TEXT",
            required_tokens=["1500", "30"],
        )
        self.assertEqual(r_bad, "FALLBACK_TEXT")

        # DM refusal in AI coordinator
        dm = await self.coordinator.handle_group_message(
            GroupMessageContext(group_chat_id=BUYER_ID, sender_id=BUYER_ID, text="ami deal korbo")
        )
        self.assertEqual(dm["action"], "dm_refused")

    # 7. Exact Live Reproduction from @tedtbuysell (2026-12-15): Never Stall After Clarifying Question!
    async def test_live_reproduction_clarifying_flow_usd_seller_answer_and_price_update(self) -> None:
        from escrow_ai_coordinator import parse_clarifying_answer

        # Verify natural item/price parser forms
        p1 = parse_clarifying_answer("Name Test account, and price 10$")
        self.assertTrue(p1.is_plausible)
        self.assertEqual(p1.item_description, "Test account")
        self.assertIsNone(p1.bdt_amount)
        self.assertEqual(p1.foreign_currency, ("USD", 10.0))

        p2 = parse_clarifying_answer("item er nam test account, price 10 dollar")
        self.assertEqual(p2.item_description, "test account")
        self.assertEqual(p2.foreign_currency, ("USD", 10.0))

        p3 = parse_clarifying_answer("test account, 10 dollar")
        self.assertEqual(p3.item_description, "test account")
        self.assertEqual(p3.foreign_currency, ("USD", 10.0))

        p4 = parse_clarifying_answer("iPhone 20 and price 12000tk")
        self.assertEqual(p4.item_description, "iPhone 20")
        self.assertEqual(p4.bdt_amount, 12000.0)

        p5 = parse_clarifying_answer("টেস্ট আইটেম, দাম ১,৫০০ টাকা")
        self.assertEqual(p5.bdt_amount, 1500.0)

        # Step 1: Mr Dulal (BUYER_ID) replies "Ei ta kinbo" to Ava (SELLER_ID)'s "Hi"
        r1 = await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=BUYER_ID,
                sender_username="buyer_bd",
                text="Ei ta kinbo",
                reply_to_user_id=SELLER_ID,
                reply_to_username="seller_bd",
                reply_to_text="Hi",
            )
        )
        self.assertTrue(r1["handled"])
        self.assertEqual(r1["action"], "clarify")
        self.assertEqual(r1["reason_code"], "clarify_amount_needed")

        # Step 2: Mr Dulal answers "Name Test account, and price 10$" (WITHOUT replying to bot)
        # MUST NOT go silent, MUST NOT invent USD->BDT conversion, MUST NOT create a deal!
        r2 = await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=BUYER_ID,
                sender_username="buyer_bd",
                text="Name Test account, and price 10$",
            )
        )
        self.assertTrue(r2["handled"])
        self.assertEqual(r2["action"], "clarify_currency")
        self.assertEqual(r2["reason_code"], "clarify_foreign_currency_bdt_needed")
        self.assertIn("$10", r2["reply_text"])
        self.assertIn("BDT", r2["reply_text"])
        self.assertEqual(len(self.store.deals), 0)

        # Step 3: Ava (SELLER_ID!) repeats "Name Test account, and price 10$" -> still visible reply, never silent
        r3 = await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=SELLER_ID,
                sender_username="seller_bd",
                text="Name Test account, and price 10$",
            )
        )
        self.assertTrue(r3["handled"])
        self.assertEqual(r3["action"], "clarify_currency")

        # Step 4: Clarifying answer "test item, dam 100 taka" -> confirm-before-create card!
        r4 = await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=BUYER_ID,
                sender_username="buyer_bd",
                text="test item, dam 100 taka",
            )
        )
        self.assertTrue(r4["handled"])
        self.assertEqual(r4["action"], "confirm_proposal")
        self.assertEqual(r4["proposal"]["amount"], 100.0)
        self.assertEqual(r4["proposal"]["fee_amount"], 20.0)  # <=1000 flat 20 BDT
        self.assertIn("হ্যাঁ, ডিল শুরু করো", [b["text"] for b in r4["buttons"]])

        # Step 5: Ava (SELLER_ID, without replying to bot!) changes item/price to "iPhone 20 and price 12000tk"
        # -> updates pending proposal and shows updated confirm-before-create card!
        r5 = await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=SELLER_ID,
                sender_username="seller_bd",
                text="iPhone 20 and price 12000tk",
            )
        )
        self.assertTrue(r5["handled"])
        self.assertEqual(r5["action"], "confirm_proposal")
        self.assertTrue(r5["updated"])
        self.assertEqual(r5["reason_code"], "clarify_proposal_updated")
        self.assertEqual(r5["proposal"]["item_description"], "iPhone 20")
        self.assertEqual(r5["proposal"]["amount"], 12000.0)
        self.assertEqual(r5["proposal"]["fee_amount"], 240.0)  # 2% of 12,000 = 240 BDT
        self.assertIn("@buyer_bd", r5["reply_text"])
        self.assertIn("@seller_bd", r5["reply_text"])
        self.assertIn("12000", r5["reply_text"])
        self.assertIn("240", r5["reply_text"])
        self.assertIn("হ্যাঁ, ডিল শুরু করো", [b["text"] for b in r5["buttons"]])
        # Still ZERO real deals created until buyer clicks Confirm!
        self.assertEqual(len(self.store.deals), 0)

        # Verify reason codes were recorded in audit log
        codes = {a.get("action") for a in self.store.audit_logs}
        self.assertIn("clarify_amount_needed", codes)
        self.assertIn("clarify_foreign_currency_bdt_needed", codes)
        self.assertIn("clarify_accepted_proposal_created", codes)
        self.assertIn("clarify_proposal_updated", codes)

    # 8. Buyer == Seller Guard & Anonymous Admin Blocked on Clarifying Answer
    async def test_buyer_equals_seller_blocked_and_anon_admin_clarify_blocked(self) -> None:
        # Buyer mentions their own username -> NO proposal created, natural Bengali prompt (no numeric ID asked)
        self_m = await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=BUYER_ID,
                sender_username="buyer_bd",
                text="@buyer_bd theke 1000 taka deal korbo",
            )
        )
        self.assertTrue(self_m["handled"])
        self.assertEqual(self_m["action"], "clarify_seller")
        self.assertIn("নিজের সাথে নিজে", self_m["reply_text"])
        self.assertNotIn("numeric", self_m["reply_text"].lower())

        # Start a legitimate clarifying draft, then anonymous admin tries to send clarifying answer -> BLOCKED!
        await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=BUYER_ID,
                sender_username="buyer_bd",
                text="Ei ta kinbo",
                reply_to_user_id=SELLER_ID,
                reply_to_username="seller_bd",
                reply_to_text="Hi",
            )
        )
        anon_ans = await self.coordinator.handle_group_message(
            GroupMessageContext(
                group_chat_id=GROUP_ID,
                sender_id=GROUP_ANONYMOUS_BOT_ID,
                sender_username="GroupAnonymousBot",
                sender_chat_id=GROUP_ID,
                text="iPhone 20 and price 12000tk",
            )
        )
        self.assertTrue(anon_ans["handled"])
        self.assertTrue(anon_ans.get("anonymous_blocked"))
        self.assertIn("Anonymous Admin", anon_ans["reply_text"])
        self.assertEqual(len(self.store.deals), 0)


if __name__ == "__main__":
    unittest.main()
