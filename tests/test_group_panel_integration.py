"""
End-to-end integration tests reproducing the exact live Mini App `/api/group-panel/*`
request path using the real `get_verified_user` payload shape (`owner_user_id`, NOT `id`).

Verifies:
1. `/api/group-panel/home` returns 200 OK (fixes live HTTP 500 KeyError('id')!).
2. Existing `@tedtbuysell` group is auto-discovered & synced without re-adding the bot.
3. Strict identity/role separation: Ava (Telegram admin + platform ADMIN_USER_IDS) gets
   `role='admin'` (NEVER 'owner'!), while Mr Dulal (Telegram creator) gets `role='owner'`.
4. All panel sections (dashboard, deals, accounting, admins, rules_agent, settings, billing, CSV)
   work cleanly for authorized roles; member & missing group get clean 403 (never 500).
"""
from __future__ import annotations

import importlib
import sys
import types
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from escrow_service import EscrowService
from escrow_store import InMemoryEscrowStore
from group_agent_brain import PerGroupSmartAgent
from group_moderation import GroupModerationService
from group_panel_service import GroupPanelService


class TestGroupPanelLiveIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.store = InMemoryEscrowStore()
        self.group_id = -1009998887776  # @tedtbuysell
        self.mr_dulal_uid = 10001       # Telegram Group Owner (Master)
        self.ava_uid = 10002            # Telegram Group Admin + Platform ADMIN_USER_IDS!
        self.member_uid = 20001         # Ordinary member

        # Note: Ava is in platform owner_ids (just like live ADMIN_USER_IDS!),
        # proving platform admin status does NOT falsely label her Group Owner of @tedtbuysell!
        self.esc = EscrowService(store=self.store, owner_ids={self.ava_uid})
        self.mod = GroupModerationService(store=self.store, owner_ids={self.ava_uid})

        async def _admin_fetcher(gid: int) -> list[dict]:
            if gid == self.group_id:
                return [
                    {
                        "user_id": self.mr_dulal_uid,
                        "username": "MrDulal",
                        "display_name": "Mr Dulal",
                        "status": "creator",
                        "is_owner": True,
                        "is_bot": False,
                    },
                    {
                        "user_id": self.ava_uid,
                        "username": "AvaAdmin",
                        "display_name": "Ava",
                        "status": "administrator",
                        "is_owner": False,
                        "is_bot": False,
                    },
                    {
                        "user_id": 999000,
                        "username": "NexaPilotAppBot",
                        "display_name": "NexaPilot",
                        "status": "administrator",
                        "is_bot": True,
                        "is_self": True,
                        "can_delete_messages": True,
                        "can_restrict_members": True,
                        "can_pin_messages": True,
                    },
                ]
            return []

        self.group_agent = PerGroupSmartAgent(
            escrow_service=self.esc,
            moderation_service=self.mod,
            bot_username="NexaPilotAppBot",
            bot_user_id=999000,
            admin_fetcher=_admin_fetcher,
        )
        self.panel_svc = GroupPanelService(
            escrow_service=self.esc,
            moderation_service=self.mod,
            group_agent=self.group_agent,
            bot_username="NexaPilotAppBot",
        )

        # Simulate existing @tedtbuysell group present in DB (e.g. from earlier deal/settings)
        # with empty telegram_admins BEFORE anyone opened My Groups!
        await self.store.upsert_group_agent_profile(
            self.group_id,
            {
                "group_title": "Test buy sell",
                "group_username": "tedtbuysell",
                "rules_text": "• ডিলের আগে আইটেমের নাম ও দাম স্পষ্ট বলতে হবে।",
                "rules_version": 2,
            },
        )
        await self.store.create_deal(
            {
                "id": "NP-LIVE1",
                "group_chat_id": self.group_id,
                "buyer_id": 3001,
                "seller_id": 3002,
                "item_description": "Test Account",
                "amount": 5000.0,
                "fee_amount": 100.0,
                "fee_payer": "seller",
                "assigned_admin_id": self.ava_uid,
                "status": "released",
            }
        )

        # Import group_panel_api cleanly with stubbed webapp_api.get_verified_user
        fake_webapp = types.ModuleType("webapp_api")
        fake_webapp.get_verified_user = lambda: {}
        self._patcher = patch.dict(sys.modules, {"webapp_api": fake_webapp})
        self._patcher.start()
        sys.modules.pop("group_panel_api", None)
        self.api = importlib.import_module("group_panel_api")
        self.api.configure_group_panel_runtime(
            panel_service=self.panel_svc,
            group_agent=self.group_agent,
            bot=None,
        )

    async def asyncTearDown(self) -> None:
        self._patcher.stop()
        sys.modules.pop("group_panel_api", None)

    @staticmethod
    def _verified_user_payload(uid: int, username: str, first_name: str) -> dict:
        """Exact return shape of webapp_api.get_verified_user() — uses `owner_user_id`, NOT `id`!"""
        return {
            "owner_user_id": uid,
            "username": username,
            "first_name": first_name,
            "start_param": "",
        }

    async def test_live_mini_app_home_and_sections_for_ava_admin_vs_mr_dulal_owner(self) -> None:
        ava_user = self._verified_user_payload(self.ava_uid, "AvaAdmin", "Ava")
        dulal_user = self._verified_user_payload(self.mr_dulal_uid, "MrDulal", "Mr Dulal")
        member_user = self._verified_user_payload(self.member_uid, "member_one", "Rafi")

        # 1. Ava opens Mini App Group Panel -> 200 OK (NO HTTP 500!), sees Test buy sell as ADMIN (NOT OWNER!)
        home_ava = await self.api.group_panel_home(user=ava_user)
        self.assertTrue(home_ava["ok"])
        self.assertEqual(home_ava["viewer"]["first_name"], "Ava")
        self.assertEqual(len(home_ava["managed_groups"]), 1)
        g_ava = home_ava["managed_groups"][0]
        self.assertEqual(g_ava["group_title"], "Test buy sell")
        self.assertEqual(g_ava["role"], "admin")
        self.assertEqual(g_ava["role_label_bn"], "Admin")
        self.assertEqual(g_ava["owner_label"], "@MrDulal")
        # Plans match group plans (trial/basic/pro/business), never legacy Premium ৳10 / Ultra ৳30
        plan_codes = [p["plan_code"] for p in home_ava["plans"]]
        self.assertEqual(plan_codes, ["trial", "basic", "pro", "business"])

        # Ava can open dashboard, accounting, and admins (read-only), but NOT owner-only settings!
        dash_ava = await self.api.get_group_panel_section(self.group_id, "dashboard", user=ava_user)
        self.assertEqual(dash_ava["role"], "admin")
        self.assertEqual(dash_ava["kpis"]["released_amount_bdt"], 5000.0)
        self.assertEqual(dash_ava["kpis"]["telegram_admins_count"], 2)

        acct_ava = await self.api.get_group_panel_section(self.group_id, "accounting", user=ava_user)
        self.assertEqual(acct_ava["total_fee_bdt"], 100.0)

        adm_ava = await self.api.get_group_panel_section(self.group_id, "admins", user=ava_user)
        self.assertFalse(adm_ava["can_manage_admins"])
        self.assertEqual(len(adm_ava["telegram_admins"]), 2)

        with self.assertRaises(HTTPException) as ctx_set:
            await self.api.get_group_panel_section(self.group_id, "settings", user=ava_user)
        self.assertEqual(ctx_set.exception.status_code, 403)

        # 2. Mr Dulal (Telegram Group Creator) opens panel -> role='owner' (Master), full access!
        home_dulal = await self.api.group_panel_home(user=dulal_user)
        self.assertEqual(home_dulal["managed_groups"][0]["role"], "owner")
        self.assertEqual(home_dulal["managed_groups"][0]["role_label_bn"], "Owner (Master)")

        for sec in ("dashboard", "deals", "accounting", "admins", "rules_agent", "watchlist", "billing", "settings", "audit"):
            res_sec = await self.api.get_group_panel_section(self.group_id, sec, user=dulal_user)
            self.assertTrue(res_sec["ok"], f"Owner should access section {sec}")

        csv_resp = await self.api.export_group_accounting_csv(self.group_id, user=dulal_user)
        self.assertIn("NP-LIVE1", csv_resp.body.decode("utf-8"))

        # 3. Ordinary member -> sees 0 managed groups & gets 403 Forbidden (NEVER 500!)
        home_mem = await self.api.group_panel_home(user=member_user)
        self.assertEqual(home_mem["managed_groups"], [])
        with self.assertRaises(HTTPException) as ctx_mem:
            await self.api.get_group_panel_section(self.group_id, "dashboard", user=member_user)
        self.assertEqual(ctx_mem.exception.status_code, 403)

        # 4. Missing / unknown group -> clean 403 Forbidden (NEVER 500!)
        with self.assertRaises(HTTPException) as ctx_miss:
            await self.api.get_group_panel_section(-1001112223334, "dashboard", user=member_user)
        self.assertEqual(ctx_miss.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
