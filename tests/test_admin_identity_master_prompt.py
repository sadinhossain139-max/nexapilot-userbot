"""
Comprehensive unit tests for:
1. Automatic Telegram Owner/Admin Sync & Role Queries ("group er owner ke?", "মালিক কে", "admin kara?", "tumi ki admin?", "ami ki admin?")
2. Group Owner = Master Natural-Language Escrow Admin Management (add/remove/limit/status, masked wallets, non-owner escalation, anonymous block)
3. Natural-Language Moderation (ban/kick/mute/warn/unmute/unban/delete, duration/reason, hierarchy, missing bot perm, member report DM)
4. Admin Private DM Notifications & Delivery-Failure /start Guidance
5. Per-Group Buy-Request / Watchlist & Availability (create, inbox redirect, match mention dedupe, list, cancel)
6. Role-Specific Buy-Sell Escrow Identity, 7-Layer Master Prompt, Context Budget, 413 Compact Retry & Truncation/Markdown/Leak Guardrails
7. Live-Test Escrow Coordinator Fixes (plain "Ei ta kinbo", pending draft non-interception of "Hey"/"tumi ke?", same-ID alias block)
"""
from __future__ import annotations

import unittest

from admin_notifications import AdminNotificationService
from escrow_ai_coordinator import EscrowAICoordinator, GroupMessageContext, ResolvedMember
from escrow_service import EscrowService
from escrow_store import InMemoryEscrowStore
from group_agent_brain import (
    GroupAgentMessage,
    PerGroupSmartAgent,
    clean_rule_instruction,
    is_reply_truncated_or_leaked,
    sanitize_user_reply,
)
from group_moderation import GroupModerationService


class RetryingMockProxy:
    """Mock Groq proxy that can simulate 413 on first call, truncated output, leaked field names, or normal replies."""

    def __init__(self, responses: list[str | Exception]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def chat_completion(self, *, messages, temperature=0.32, max_tokens=420, **kwargs):
        self.calls.append({"messages": messages, "temperature": temperature, "max_tokens": max_tokens})
        nxt = self.responses.pop(0) if self.responses else "OK."
        if isinstance(nxt, Exception):
            raise nxt
        return {"choices": [{"message": {"content": nxt}}]}


class TestAdminIdentityMasterPromptAndModeration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.store = InMemoryEscrowStore()
        self.group_id = -1007777777777
        self.group_b = -1008888888888
        self.bot_uid = 999000
        self.owner_uid = 10001  # Mr Dulal (Telegram group owner/master)
        self.tg_admin_uid = 10002  # Ava (Telegram group admin)
        self.member_uid = 20001  # Buyer / regular member
        self.target_uid = 20002  # Target member

        self.esc = EscrowService(store=self.store, owner_ids={999999})
        self.mod = GroupModerationService(store=self.store, owner_ids={999999})

        self.sent_dms: list[tuple[int, str]] = []
        self.fail_dm_for: set[int] = set()

        async def _dm_sender(uid: int, text: str, buttons=None) -> bool:
            if uid in self.fail_dm_for:
                return False
            self.sent_dms.append((uid, text))
            return True

        self.notifier = AdminNotificationService(
            dm_sender=_dm_sender, store=self.store, bot_username="NexaPilotAppBot"
        )

        self.mock_tg_admins: list[dict] = [
            {
                "user_id": self.owner_uid,
                "username": "MrDulal",
                "display_name": "Mr Dulal",
                "status": "creator",
                "is_owner": True,
                "is_bot": False,
                "can_restrict_members": True,
                "can_delete_messages": True,
                "can_promote_members": True,
            },
            {
                "user_id": self.tg_admin_uid,
                "username": "AvaAdmin",
                "display_name": "Ava",
                "status": "administrator",
                "is_owner": False,
                "is_bot": False,
                "can_restrict_members": True,
                "can_delete_messages": True,
            },
            {
                "user_id": self.bot_uid,
                "username": "NexaPilotAppBot",
                "display_name": "NexaPilot",
                "status": "administrator",
                "is_bot": True,
                "is_self": True,
                "can_restrict_members": True,
                "can_delete_messages": True,
                "can_pin_messages": True,
            },
        ]

        async def _admin_fetcher(gid: int) -> list[dict]:
            if gid == self.group_id:
                return list(self.mock_tg_admins)
            return []

        async def _member_resolver(gid: int, uname: str):
            table = {
                "mrdulal": ResolvedMember(user_id=self.owner_uid, username="MrDulal", display_name="Mr Dulal", is_member=True),
                "mdulal_alias": ResolvedMember(user_id=self.owner_uid, username="MrDulal", display_name="Mr Dulal", is_member=True),
                "avaadmin": ResolvedMember(user_id=self.tg_admin_uid, username="AvaAdmin", display_name="Ava", is_member=True),
                "member_one": ResolvedMember(user_id=self.member_uid, username="member_one", display_name="Rafi", is_member=True),
                "spammer_x": ResolvedMember(user_id=self.target_uid, username="spammer_x", display_name="Spammer", is_member=True),
            }
            return table.get(uname.lower())

        self.admin_fetcher = _admin_fetcher
        self.member_resolver = _member_resolver

    def _make_agent(self, proxy=None) -> PerGroupSmartAgent:
        return PerGroupSmartAgent(
            escrow_service=self.esc,
            moderation_service=self.mod,
            proxy_pool=proxy,
            bot_username="NexaPilotAppBot",
            bot_user_id=self.bot_uid,
            admin_fetcher=self.admin_fetcher,
            member_resolver=self.member_resolver,
            notifier=self.notifier,
            user_cooldown_sec=0.0,
            group_max_per_minute=50,
        )

    # 1. Admin Identity Sync + Owner/Admin Queries (NEVER "0 admins")
    async def test_telegram_admin_sync_and_role_queries(self) -> None:
        agent = self._make_agent()

        # Empty escrow registry, but Telegram has Owner (Mr Dulal) + Admin (Ava)
        r1 = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.member_uid,
                text="Nexa, group er owner ke, admin kara?",
            )
        )
        self.assertTrue(r1["handled"])
        self.assertEqual(r1["route"], "admin_role_list")
        self.assertIn("Mr Dulal", r1["reply_text"])
        self.assertIn("@MrDulal", r1["reply_text"])
        self.assertIn("@AvaAdmin", r1["reply_text"])
        self.assertNotIn("0 admins", r1["reply_text"].lower())
        self.assertNotIn("online_escrow_admins_count", r1["reply_text"])

        # Bengali "মালিক কে" names synced owner
        r_bn = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.member_uid,
                text="মালিক কে",
            )
        )
        self.assertTrue(r_bn["handled"])
        self.assertIn("Mr Dulal", r_bn["reply_text"])

        # "tumi ki admin?" & "ami ki admin?"
        r_bot = await agent.handle_message(
            GroupAgentMessage(group_chat_id=self.group_id, group_title="Test buy sell", sender_id=self.member_uid, text="Nexa, tumi ki admin?")
        )
        self.assertIn("Restrict Members", r_bot["reply_text"])

        r_me = await agent.handle_message(
            GroupAgentMessage(group_chat_id=self.group_id, group_title="Test buy sell", sender_id=self.owner_uid, text="Nexa, ami ki admin?")
        )
        self.assertIn("Owner (Master)", r_me["reply_text"])

        # Sync refresh after promotion/demotion
        self.mock_tg_admins.append(
            {"user_id": 10003, "username": "NewAdmin", "display_name": "Karim", "status": "administrator", "is_owner": False, "is_bot": False}
        )
        r_after = await agent.handle_message(
            GroupAgentMessage(group_chat_id=self.group_id, group_title="Test buy sell", sender_id=self.member_uid, text="Nexa, admin list bolo")
        )
        self.assertIn("@NewAdmin", r_after["reply_text"])

    # 2. Owner-Master Natural Admin Management + Masked Wallet + Escalation + Anonymous Block
    async def test_owner_master_admin_management_and_escalation(self) -> None:
        agent = self._make_agent()

        # Owner ambiguous request "থেকে অ্যাডমিন দাও" -> clarifying question, NEVER silence!
        r_amb = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.owner_uid,
                sender_username="MrDulal",
                text="থেকে অ্যাডমিন দাও",
            )
        )
        self.assertTrue(r_amb["handled"])
        self.assertEqual(r_amb["route"], "admin_mgmt_clarify_target")

        # Non-owner "একে এডমিন দাওতো" replying to target -> refused, names Mr Dulal, DM-escalated to owner!
        self.sent_dms.clear()
        r_non = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.tg_admin_uid,
                sender_username="AvaAdmin",
                text="একে এডমিন দাওতো",
                reply_to_user_id=self.member_uid,
                reply_to_username="member_one",
                reply_to_display_name="Rafi",
            )
        )
        self.assertTrue(r_non["handled"])
        self.assertTrue(r_non.get("permission_denied"))
        self.assertTrue(r_non.get("escalated_to_owner"))
        self.assertIn("Mr Dulal", r_non["reply_text"])
        self.assertTrue(any(uid == self.owner_uid for uid, _ in self.sent_dms))

        # Owner adds @AvaAdmin with bKash number -> wallet masked in group & DM!
        self.sent_dms.clear()
        r_add = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.owner_uid,
                sender_username="MrDulal",
                text="Nexa, @AvaAdmin ke escrow admin hisebe add koro 01712345678 limit 8000 taka",
            )
        )
        self.assertTrue(r_add["handled"])
        self.assertEqual(r_add["route"], "admin_added")
        self.assertIn("********678", r_add["reply_text"])
        self.assertNotIn("01712345678", r_add["reply_text"])
        self.assertTrue(any(uid == self.tg_admin_uid for uid, _ in self.sent_dms))

        # Owner updates limit, marks inactive, then removes
        r_lim = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.owner_uid,
                text="Nexa, @AvaAdmin er limit 15000 taka koro",
            )
        )
        self.assertEqual(r_lim["route"], "admin_limit_updated")
        self.assertEqual(r_lim["new_limit"], 15000.0)

        r_inact = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.owner_uid,
                text="Nexa, @AvaAdmin ke ekhon inactive rakho",
            )
        )
        self.assertEqual(r_inact["route"], "admin_status_updated")
        self.assertFalse(r_inact["is_active"])

        r_rem = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.owner_uid,
                text="Nexa, @AvaAdmin ke admin theke soriye dao",
            )
        )
        self.assertEqual(r_rem["route"], "admin_removed")

        # Anonymous admin blocked with Bengali warning
        r_anon = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=1087968824,
                sender_username="GroupAnonymousBot",
                sender_chat_id=self.group_id,
                text="Nexa, @AvaAdmin ke escrow admin hisebe add koro",
            )
        )
        self.assertTrue(r_anon.get("anonymous_blocked"))

    # 3. Natural-Language Moderation (Ban/Kick/Mute/Warn/Unmute/Unban/Delete + Hierarchy + Missing Perm + Member Report)
    async def test_natural_language_moderation_and_hierarchy(self) -> None:
        agent = self._make_agent()

        # Mute with duration "1 ghonta" via reply
        r_mute = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.tg_admin_uid,
                sender_username="AvaAdmin",
                text="Nexa, ei loktake 1 ghonta mute dao, spam kortese",
                reply_to_user_id=self.target_uid,
                reply_to_username="spammer_x",
            )
        )
        self.assertEqual(r_mute["route"], "moderation_mute")
        self.assertEqual(r_mute["telegram_moderation_action"]["duration_seconds"], 3600)

        # Warn with reason
        r_warn = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.tg_admin_uid,
                sender_username="AvaAdmin",
                text="Nexa, warning dao, inbox deal korte bolse",
                reply_to_user_id=self.target_uid,
                reply_to_username="spammer_x",
            )
        )
        self.assertEqual(r_warn["route"], "moderation_warn")

        # Ambiguous target -> asks clarifying question, NEVER guesses!
        r_amb = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.tg_admin_uid,
                text="Nexa, ban maro",
            )
        )
        self.assertEqual(r_amb["route"], "moderation_clarify_target")

        # Hierarchy protection: Telegram admin CANNOT ban Group Owner!
        r_hier = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.tg_admin_uid,
                text="Nexa, eke ban maro",
                reply_to_user_id=self.owner_uid,
                reply_to_username="MrDulal",
            )
        )
        self.assertEqual(r_hier["route"], "moderation_hierarchy_blocked")

        # Ordinary member ordering ban -> refused + forwarded as private DM report to admins!
        self.sent_dms.clear()
        r_mem = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.member_uid,
                sender_username="member_one",
                text="Nexa, @spammer_x ke ban maro, scammer",
            )
        )
        self.assertEqual(r_mem["route"], "moderation_report_forwarded")
        self.assertTrue(r_mem.get("report_forwarded"))
        self.assertTrue(any(uid == self.owner_uid for uid, _ in self.sent_dms))

        # Missing bot permission -> explains exact permission needed
        self.mock_tg_admins[2]["can_restrict_members"] = False
        r_perm = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.owner_uid,
                text="Nexa, @spammer_x ke kick koro",
            )
        )
        self.assertEqual(r_perm["route"], "moderation_missing_bot_perm")
        self.assertIn("Restrict Members", r_perm["reply_text"])

    # 4. Admin DM Failure Handling (/start guidance + audit, never silent)
    async def test_admin_dm_failure_gives_start_bot_guidance(self) -> None:
        self.fail_dm_for.add(self.owner_uid)
        dm_res = await self.notifier.notify_admins(
            group_chat_id=self.group_id,
            group_title="Test buy sell",
            event_type="new_deal_offer",
            target_admin_ids=[self.owner_uid],
            admin_usernames={self.owner_uid: "MrDulal"},
            lang="bn",
            message_text=AdminNotificationService.format_deal_offer_dm(
                group_title="Test buy sell",
                deal_id="NP-99AA",
                buyer_tag="@member_one",
                seller_tag="@AvaAdmin",
                item_name="Redmi Note 12",
                amount_bdt=14000,
                fee_bdt=280,
            ),
        )
        self.assertEqual(dm_res["failed_ids"], [self.owner_uid])
        self.assertIn("@NexaPilotAppBot", dm_res["start_bot_notice"])
        self.assertIn("/start", dm_res["start_bot_notice"])

    # 5. Buy-Request / Watchlist & Availability (create, inbox redirect, match dedupe, list, cancel)
    async def test_watchlist_and_availability_flow(self) -> None:
        agent = self._make_agent()

        # Availability with no listing yet -> honest no-listing + offers watchlist
        r_avail = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.member_uid,
                sender_username="member_one",
                text="এখানে কি কোন মোবাইল পাওয়া যাবে আমি কিনতে চাই",
            )
        )
        self.assertEqual(r_avail["route"], "availability_check")
        self.assertEqual(r_avail["matches_found"], 0)

        # Inbox watch request -> refuses inbox & creates group watchlist!
        r_wl = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.member_uid,
                sender_username="member_one",
                text="14000 redmi এই মোবাইল যদি পাও আমাকে ইনবক্স করে দিও",
            )
        )
        self.assertEqual(r_wl["route"], "watchlist_created")
        self.assertTrue(r_wl.get("inbox_redirected"))
        self.assertIn("মেনশন", r_wl["reply_text"])

        # Matching sale post -> mentions requester in group ONCE (deduped on repeat!)
        r_match = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.tg_admin_uid,
                sender_username="AvaAdmin",
                text="Redmi Note 12 mobile sell korbo 13500 taka",
            )
        )
        self.assertEqual(r_match["route"], "watchlist_match_notified")
        self.assertIn("@member_one", r_match["reply_text"])

        r_dup = await agent.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.tg_admin_uid,
                sender_username="AvaAdmin",
                text="Redmi Note 12 mobile sell korbo 13500 taka",
            )
        )
        self.assertFalse(r_dup["handled"])  # Deduped — no spam!

        # List & Cancel watchlist
        r_list = await agent.handle_message(
            GroupAgentMessage(group_chat_id=self.group_id, group_title="Test buy sell", sender_id=self.member_uid, text="amar watchlist bolo")
        )
        self.assertEqual(r_list["route"], "watchlist_view")
        self.assertIn("redmi", r_list["reply_text"].lower())

        r_cancel = await agent.handle_message(
            GroupAgentMessage(group_chat_id=self.group_id, group_title="Test buy sell", sender_id=self.member_uid, text="Redmi watch bondho koro")
        )
        self.assertEqual(r_cancel["route"], "watchlist_cancelled")
        self.assertEqual(r_cancel["removed_count"], 1)

    # 6. Role-Specific Identity, 7-Layer Prompt, Context Budget, 413 Retry, Rule Prefix Strip & Truncation Guard
    async def test_identity_layered_prompt_context_budget_and_413_retry(self) -> None:
        # Identity in Bangla, Banglish, English includes group name & buy-sell escrow medium role
        agent = self._make_agent(proxy=None)
        for q, expected_lang in [("তোমার নাম কি?", "bn"), ("Nexa, tumi ke?", "banglish"), ("Nexa, who are you?", "en")]:
            r_id = await agent.handle_message(
                GroupAgentMessage(
                    group_chat_id=self.group_id,
                    group_title="Test buy sell",
                    sender_id=self.member_uid,
                    text=q,
                )
            )
            self.assertEqual(r_id["lang"], expected_lang)
            self.assertIn("Test buy sell", r_id["reply_text"])
            self.assertIn("escrow", r_id["reply_text"].lower())
            self.assertNotIn("online_escrow_admins_count", r_id["reply_text"])
            self.assertNotIn("**", r_id["reply_text"])

        # Rule prefix stripping ("mone rakho" stripped!)
        cleaned = clean_rule_instruction(
            "Nexa, mone rakho ei test group e deal er age item er nam ar dam clear kore bolte hobe",
            "NexaPilotAppBot",
        )
        self.assertFalse(cleaned.lower().startswith("mone rakho"))
        self.assertTrue(cleaned.lower().startswith("ei test group"))

        # Truncation / internal-field leak / markdown sanitizer checks
        self.assertTrue(is_reply_truncated_or_leaked("ফি হবে ২৮০ BD"))
        self.assertTrue(is_reply_truncated_or_leaked("online_escrow_admins_count = 0"))
        self.assertEqual(sanitize_user_reply("**Bold** 01712345678"), "Bold ********678")

        # 7-layer prompt builder + long history budget cap
        long_history = [
            {"username": f"u{i}", "text": f"Long chatter message number {i} " + ("x" * 160)}
            for i in range(40)
        ]
        profile = await agent.get_or_init_profile(self.group_id, group_title="Test buy sell")
        sys_p, usr_p, stats = agent.build_layered_prompt(
            msg=GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.member_uid,
                text="Nexa, help me understand how this works",
                recent_messages=long_history,
            ),
            profile=profile,
            lang="en",
            route="general_qa",
            human_facts=["Exact fee: 20 BDT."],
        )
        self.assertIn("LAYER 1 [CORE IDENTITY & SAFETY]", sys_p)
        self.assertIn("LAYER 2 [GROUP PROFILE]", sys_p)
        self.assertIn("Test buy sell", sys_p)
        self.assertIn("LAYER 7 [CURRENT REQUEST]", usr_p)
        self.assertLessEqual(stats["prompt_chars"], agent.max_prompt_chars)
        self.assertNotIn("online_escrow_admins_count", sys_p + usr_p)

        # 413 Retry with compact context succeeds cleanly on 2nd attempt!
        retry_proxy = RetryingMockProxy([
            RuntimeError("HTTP 413: Request too large for model"),
            "Sure! I'm happy to help you with that in Test buy sell.",
        ])
        agent_retry = self._make_agent(proxy=retry_proxy)
        r_413 = await agent_retry.handle_message(
            GroupAgentMessage(
                group_chat_id=self.group_id,
                group_title="Test buy sell",
                sender_id=self.member_uid,
                text="Nexa, can you explain how safe buying works here?",
                recent_messages=long_history,
            )
        )
        self.assertTrue(r_413["handled"])
        self.assertEqual(len(retry_proxy.calls), 2)
        self.assertTrue(r_413["budget_stats"]["retried_compact"])

    # 7. Live-Test Escrow Coordinator Fixes (plain "Ei ta kinbo", pending draft non-interception, same-ID alias block)
    async def test_live_escrow_coordinator_fixes(self) -> None:
        coord = EscrowAICoordinator(
            escrow_service=self.esc,
            moderation_service=self.mod,
            member_resolver=self.member_resolver,
        )

        # Plain non-reply "Ei ta kinbo" NEVER goes silent!
        r_plain = await coord.handle_group_message(
            GroupMessageContext(
                group_chat_id=self.group_id,
                sender_id=self.member_uid,
                sender_username="member_one",
                sender_display_name="Rafi",
                text="Ei ta kinbo",
            )
        )
        self.assertTrue(r_plain["handled"])
        self.assertTrue(bool(r_plain["reply_text"]))

        # Pending draft MUST NOT intercept "Hey", "Hop Tumi ke", or "Nexa, rules bolo"!
        for non_draft in ("Hey", "Hop Tumi ke", "Nexa, rules bolo", "fee koto?"):
            r_pass = await coord.handle_group_message(
                GroupMessageContext(
                    group_chat_id=self.group_id,
                    sender_id=self.member_uid,
                    sender_username="member_one",
                    text=non_draft,
                    reply_to_is_bot=True,
                )
            )
            self.assertFalse(r_pass["handled"], f"Pending draft should NOT swallow: {non_draft!r}")

        # Same numeric ID via alias username (@mdulal_alias resolves to owner_uid == buyer_id) -> BLOCKED!
        r_same = await coord.handle_group_message(
            GroupMessageContext(
                group_chat_id=self.group_id,
                sender_id=self.owner_uid,
                sender_username="MrDulal",
                sender_display_name="Mr Dulal",
                text="@mdulal_alias theke iPhone 20 kinbo 12000 taka, deal korbo",
            )
        )
        self.assertTrue(r_same["handled"])
        self.assertIsNone(r_same.get("proposal"))
        self.assertIn("নিজের", r_same["reply_text"])


if __name__ == "__main__":
    unittest.main()
