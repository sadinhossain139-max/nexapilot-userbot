"""
Comprehensive unit tests for NexaPilot Group Onboarding, Configurable Paid Plans,
Manual TrxID Billing, Existing Group Claiming (@tedtbuysell), and Per-Group Control Panel.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from admin_notifications import AdminNotificationService
from escrow_service import EscrowPermissionError, EscrowService, EscrowValidationError
from escrow_store import InMemoryEscrowStore
from group_moderation import GroupModerationService
from group_panel_service import GroupPanelService


class TestGroupOnboardingAndControlPanel(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.store = InMemoryEscrowStore()
        self.platform_owner_id = 90001
        self.group_owner_id = 10001  # Mr Dulal
        self.group_admin_id = 10002  # Ava
        self.member_id = 20001       # Ordinary member
        self.group_a = -1005555555551
        self.group_b = -1005555555552

        self.esc = EscrowService(store=self.store, owner_ids={self.platform_owner_id})
        self.mod = GroupModerationService(store=self.store, owner_ids={self.platform_owner_id})

        self.dms: list[tuple[int, str]] = []

        async def _dm_sender(uid: int, text: str, buttons=None) -> bool:
            self.dms.append((uid, text))
            return True

        self.notifier = AdminNotificationService(
            dm_sender=_dm_sender, store=self.store, bot_username="NexaPilotAppBot"
        )
        self.panel = GroupPanelService(
            escrow_service=self.esc,
            moderation_service=self.mod,
            notifier=self.notifier,
            bot_username="NexaPilotAppBot",
        )

        self.synced_admins_a = [
            {"user_id": self.group_owner_id, "username": "MrDulal", "display_name": "Mr Dulal", "status": "creator", "is_owner": True, "is_bot": False},
            {"user_id": self.group_admin_id, "username": "AvaAdmin", "display_name": "Ava", "status": "administrator", "is_owner": False, "is_bot": False},
        ]
        self.full_bot_perms = {
            "is_admin": True,
            "can_delete_messages": True,
            "can_restrict_members": True,
            "can_pin_messages": True,
        }

    # 1. Ordinary member adds bot -> stays pending/inactive, NO panel access, owner DM-notified
    async def test_member_adds_bot_stays_pending_and_panel_denied(self) -> None:
        res = await self.panel.on_bot_added_to_group(
            group_chat_id=self.group_a,
            group_title="Test buy sell",
            group_username="tedtbuysell",
            added_by_user_id=self.member_id,
            synced_admins=self.synced_admins_a,
            bot_permissions=self.full_bot_perms,
        )
        self.assertEqual(res["status"], "pending_owner_verification")
        self.assertFalse(res["panel_enabled_for_adder"])
        self.assertFalse(res["escrow_active"])
        self.assertIn("ওনার", res["group_message_bn"])
        # Owner & admin got private DM alert
        self.assertTrue(any(uid == self.group_owner_id for uid, _ in self.dms))

        # Member MUST be denied access to every panel section!
        with self.assertRaises(EscrowPermissionError):
            await self.panel.get_group_panel_section(self.group_a, self.member_id, "dashboard")
        self.assertEqual(await self.panel.list_user_managed_groups(self.member_id), [])

    # 2. Owner adds bot -> missing perm check -> recheck -> resumable wizard -> activate + admin limited perms
    async def test_owner_onboarding_wizard_recheck_activate_and_role_permissions(self) -> None:
        missing_perms = {"is_admin": True, "can_delete_messages": True, "can_restrict_members": False, "can_pin_messages": False}
        res = await self.panel.on_bot_added_to_group(
            group_chat_id=self.group_a,
            group_title="Test buy sell",
            added_by_user_id=self.group_owner_id,
            synced_admins=self.synced_admins_a,
            bot_permissions=missing_perms,
        )
        self.assertEqual(res["status"], "setup_in_progress")
        self.assertFalse(res["bot_permissions_ok"])
        self.assertEqual(len(res["missing_permissions"]), 2)

        # Activation blocked while permissions are missing
        act_fail = await self.panel.activate_group(group_chat_id=self.group_a, actor_user_id=self.group_owner_id)
        self.assertFalse(act_fail["activated"])

        # Owner grants permissions & taps "ঠিক করেছি, আবার যাচাই করুন"
        recheck = await self.panel.recheck_bot_permissions(
            group_chat_id=self.group_a, actor_user_id=self.group_owner_id, bot_permissions=self.full_bot_perms
        )
        self.assertTrue(recheck["bot_permissions_ok"])

        # Resumable setup wizard steps
        s1 = await self.panel.advance_wizard_step(
            group_chat_id=self.group_a,
            actor_user_id=self.group_owner_id,
            step="language_tone",
            step_data={"language": "bn", "tone": "friendly"},
        )
        self.assertEqual(s1["next_step"], "plan_confirm")

        # Activate group with launch announcement
        act_ok = await self.panel.activate_group(
            group_chat_id=self.group_a, actor_user_id=self.group_owner_id, post_announcement=True
        )
        self.assertTrue(act_ok["activated"])
        self.assertIn("Test buy sell", act_ok["launch_announcement_bn"])

        # Telegram Admin has limited permissions by default: can view accounting, CANNOT edit settings!
        acct = await self.panel.get_group_panel_section(self.group_a, self.group_admin_id, "accounting")
        self.assertEqual(acct["section"], "accounting")
        with self.assertRaises(EscrowPermissionError):
            await self.panel.get_group_panel_section(self.group_a, self.group_admin_id, "settings")

        # Owner grants settings permission -> now admin can view settings (still CANNOT manage admins!)
        await self.panel.set_admin_panel_permissions(
            group_chat_id=self.group_a,
            owner_user_id=self.group_owner_id,
            target_admin_id=self.group_admin_id,
            permissions={"can_view_accounting": True, "can_manage_settings": True},
        )
        sec_set = await self.panel.get_group_panel_section(self.group_a, self.group_admin_id, "settings")
        self.assertEqual(sec_set["section"], "settings")
        adm_sec = await self.panel.get_group_panel_section(self.group_a, self.group_admin_id, "admins")
        self.assertFalse(adm_sec["can_manage_admins"])

    # 3. Configurable Plan Catalogue, Trial, Manual TrxID Billing (no auto-activate) & Expiry/Grace
    async def test_plans_manual_billing_and_expiry_grace(self) -> None:
        await self.panel.on_bot_added_to_group(
            group_chat_id=self.group_a,
            group_title="Test buy sell",
            added_by_user_id=self.group_owner_id,
            synced_admins=self.synced_admins_a,
            bot_permissions=self.full_bot_perms,
        )

        # Platform owner edits plan price; non-owner refused
        with self.assertRaises(EscrowPermissionError):
            await self.panel.update_plan_config(
                platform_owner_id=self.group_owner_id, plan_code="basic", updates={"price_bdt": 199}
            )
        updated_plan = await self.panel.update_plan_config(
            platform_owner_id=self.platform_owner_id, plan_code="basic", updates={"price_bdt": 349, "monthly_deal_limit": 200}
        )
        self.assertEqual(updated_plan["price_bdt"], 349.0)
        self.assertFalse(updated_plan["is_default_seed"])

        # Trial activates without payment; cannot activate Trial twice
        trial_sub = await self.panel.activate_trial(self.group_a, self.group_owner_id)
        self.assertEqual(trial_sub["status"], "trial")
        with self.assertRaises(EscrowValidationError):
            await self.panel.activate_trial(self.group_a, self.group_owner_id)

        # Manual TrxID submission stays PENDING (NEVER auto-activates!)
        pay = await self.panel.submit_plan_payment(
            group_chat_id=self.group_a,
            payer_user_id=self.group_owner_id,
            plan_code="pro",
            payment_method="bkash",
            amount_bdt=799,
            trx_id="BKASH998877",
        )
        self.assertEqual(pay["status"], "pending")
        self.assertEqual(self.panel._subscriptions[self.group_a]["plan_code"], "trial")  # Still trial!

        # Platform owner manually Approves -> Pro plan activates!
        rev = await self.panel.review_plan_payment(
            platform_owner_id=self.platform_owner_id, payment_id=pay["payment_id"], approve=True, note="Verified"
        )
        self.assertEqual(rev["payment"]["status"], "approved")
        self.assertEqual(rev["subscription"]["plan_code"], "pro")
        self.assertEqual(rev["subscription"]["status"], "active")

        # Grace period vs Post-grace Expired check
        exp_dt = datetime.fromisoformat(rev["subscription"]["expires_at"])
        grace_st = self.panel.check_group_plan_status(self.group_a, now_dt=exp_dt + timedelta(days=1))
        self.assertEqual(grace_st["status"], "grace")
        self.assertTrue(grace_st["can_create_deals"])

        expired_st = self.panel.check_group_plan_status(self.group_a, now_dt=exp_dt + timedelta(days=5))
        self.assertEqual(expired_st["status"], "expired")
        self.assertFalse(expired_st["can_create_deals"])
        self.assertIn("মেয়াদ শেষ", expired_st["pause_notice_bn"])

    # 4. Deterministic Accounting, CSV Export & Per-Group Isolation
    async def test_accounting_totals_csv_and_group_isolation(self) -> None:
        await self.panel.on_bot_added_to_group(
            group_chat_id=self.group_a,
            group_title="Group Alpha",
            added_by_user_id=self.group_owner_id,
            synced_admins=self.synced_admins_a,
            bot_permissions=self.full_bot_perms,
        )
        # Seed deterministic deals in Group A and Group B
        await self.store.create_deal(
            {
                "id": "NP-A1",
                "group_chat_id": self.group_a,
                "buyer_id": 3001,
                "seller_id": 3002,
                "item_description": "Redmi Note 12",
                "amount": 10000.0,
                "fee_amount": 200.0,
                "fee_payer": "seller",
                "assigned_admin_id": self.group_admin_id,
                "trx_id": "TRXALPHA9999",
                "status": "released",
            }
        )
        await self.store.create_deal(
            {
                "id": "NP-A2",
                "group_chat_id": self.group_a,
                "buyer_id": 3003,
                "seller_id": 3004,
                "item_description": "PUBG Account",
                "amount": 2000.0,
                "fee_amount": 40.0,
                "fee_payer": "buyer",
                "assigned_admin_id": self.group_admin_id,
                "status": "payment_verified",
            }
        )
        await self.store.create_deal(
            {
                "id": "NP-B1",
                "group_chat_id": self.group_b,
                "buyer_id": 4001,
                "seller_id": 4002,
                "item_description": "Other Group Item",
                "amount": 99999.0,
                "fee_amount": 1999.0,
                "status": "released",
            }
        )

        acct = await self.panel.get_group_accounting(self.group_a, self.group_owner_id)
        self.assertEqual(acct["total_deals"], 2)
        self.assertEqual(acct["released_amount_bdt"], 10000.0)
        self.assertEqual(acct["held_amount_bdt"], 2000.0)
        self.assertEqual(acct["total_fee_bdt"], 200.0)  # Group B's 1999 MUST NOT leak!

        csv_out = await self.panel.export_group_accounting_csv(self.group_a, self.group_owner_id)
        self.assertIn("NP-A1", csv_out)
        self.assertIn("***9999", csv_out)
        self.assertNotIn("TRXALPHA9999", csv_out)
        self.assertNotIn("NP-B1", csv_out)

    # 5. Existing @tedtbuysell Claim Flow Preserves Existing Rules, Deals & History
    async def test_claim_existing_group_preserves_rules_and_deals(self) -> None:
        # Pre-existing rules & deal before claiming!
        await self.store.upsert_group_agent_profile(
            self.group_a,
            {
                "group_title": "Test buy sell",
                "group_username": "tedtbuysell",
                "rules_text": "• ডিলের আগে আইটেমের নাম ও দাম পরিষ্কার বলতে হবে।",
                "rules_version": 2,
            },
        )
        await self.store.create_deal(
            {
                "id": "NP-OLD1",
                "group_chat_id": self.group_a,
                "buyer_id": 5001,
                "seller_id": 5002,
                "item_description": "Old iPhone",
                "amount": 12000.0,
                "fee_amount": 240.0,
                "status": "released",
            }
        )

        claimed = await self.panel.claim_existing_group(
            group_chat_id=self.group_a,
            actor_user_id=self.group_owner_id,
            group_title="Test buy sell",
            group_username="tedtbuysell",
            synced_admins=self.synced_admins_a,
            bot_permissions=self.full_bot_perms,
        )
        self.assertTrue(claimed["claimed"])
        self.assertEqual(claimed["role"], "owner")
        self.assertEqual(claimed["subscription"]["plan_code"], "trial")

        # Existing rules v2 and old deal MUST still be 100% intact!
        rules_sec = await self.panel.get_group_panel_section(self.group_a, self.group_owner_id, "rules_agent")
        self.assertEqual(rules_sec["rules_version"], 2)
        self.assertIn("ডিলের আগে", rules_sec["rules_text"])
        acct = await self.panel.get_group_accounting(self.group_a, self.group_owner_id)
        self.assertEqual(acct["released_amount_bdt"], 12000.0)

        # Managed groups list shows Test buy sell for Mr Dulal (Owner), empty for ordinary member
        owner_groups = await self.panel.list_user_managed_groups(self.group_owner_id)
        self.assertEqual(len(owner_groups), 1)
        self.assertEqual(owner_groups[0]["group_title"], "Test buy sell")
        self.assertEqual(owner_groups[0]["role"], "owner")

        # Add-to-group deep link includes required admin permissions
        link_info = self.panel.build_add_to_group_link("trial")
        self.assertIn("startgroup=setup_trial", link_info["add_group_url"])
        self.assertIn("delete_messages", link_info["add_group_url"])
        self.assertIn("restrict_users", link_info["add_group_url"])


if __name__ == "__main__":
    unittest.main()
