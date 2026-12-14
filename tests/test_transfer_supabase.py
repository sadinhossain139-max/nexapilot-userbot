from __future__ import annotations

import json
import os
import unittest
import urllib.parse
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tools.transfer_supabase import (
    COMPLETION_MARKER_KEY,
    COMPLETION_MARKER_TABLE,
    HttpResponse,
    SupabaseDataTransfer,
    discover_tables_from_schemas,
    format_report_text,
    redact_secrets,
    run_transfer_from_env,
)

OLD_URL = "https://old-project.supabase.co"
NEW_URL = "https://ydijmwlnhqoluceauinr.supabase.co"
OLD_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.oldpayload123456.oldsignature999"
NEW_KEY = "sb_secret_SuperSecretNewServiceRoleKey12345"


class MockSupabaseHttpTransport:
    """In-memory mocked PostgREST + Auth + Storage HTTP transport for unit tests."""

    def __init__(
        self,
        *,
        old_db: dict[str, list[dict[str, Any]]],
        new_db: dict[str, list[dict[str, Any]]],
        auth_users_count: int = 3,
        storage_buckets: dict[str, list[dict[str, Any]]] | None = None,
        drop_rows_on_upsert_table: str | None = None,
    ) -> None:
        self.old_db = {k: list(v) for k, v in old_db.items()}
        self.new_db = {k: list(v) for k, v in new_db.items()}
        self.auth_users_count = auth_users_count
        self.storage_buckets = storage_buckets or {}
        self.drop_rows_on_upsert_table = drop_rows_on_upsert_table
        self.requests: list[dict[str, Any]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        timeout: float = 30.0,
    ) -> HttpResponse:
        hdrs = headers or {}
        self.requests.append(
            {"method": method.upper(), "url": url, "headers": dict(hdrs), "json_body": json_body}
        )
        parsed = urllib.parse.urlparse(url)
        is_old = url.startswith(OLD_URL)
        is_new = url.startswith(NEW_URL)
        db = self.old_db if is_old else (self.new_db if is_new else {})

        # Auth detect endpoint
        if parsed.path == "/auth/v1/admin/users":
            return HttpResponse(
                200,
                {"X-Total-Count": str(self.auth_users_count)},
                json.dumps({"users": [{"id": "u1"}]}),
            )

        # Storage bucket list
        if parsed.path == "/storage/v1/bucket":
            buckets = [{"id": b, "name": b, "public": False} for b in self.storage_buckets]
            return HttpResponse(200, {}, json.dumps(buckets))

        # Storage object list
        if parsed.path.startswith("/storage/v1/object/list/"):
            bid = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
            return HttpResponse(200, {}, json.dumps(self.storage_buckets.get(bid, [])))

        # PostgREST table endpoints
        if parsed.path.startswith("/rest/v1/"):
            table = urllib.parse.unquote(parsed.path[len("/rest/v1/") :])
            qs = urllib.parse.parse_qs(parsed.query)

            if table not in db:
                return HttpResponse(404, {}, json.dumps({"code": "PGRST205", "message": "Could not find the table"}))

            if method.upper() == "GET":
                rows = list(db[table])
                # Handle completion marker filter ?key=eq.data_transfer_completed_v1
                if "key" in qs and qs["key"][0].startswith("eq."):
                    want = qs["key"][0][3:]
                    rows = [r for r in rows if r.get("key") == want]
                    return HttpResponse(200, {"Content-Range": f"0-{max(0, len(rows)-1)}/{len(rows)}"}, json.dumps(rows))

                total = len(rows)
                rng = hdrs.get("Range", "")
                if rng and "-" in rng:
                    s_str, e_str = rng.split("-", 1)
                    start, end = int(s_str), int(e_str)
                    if total == 0 or start >= total:
                        return HttpResponse(416, {"Content-Range": f"*/{total}"}, "")
                    sliced = rows[start : end + 1]
                    actual_end = start + len(sliced) - 1
                    return HttpResponse(
                        206 if len(sliced) < total else 200,
                        {"Content-Range": f"{start}-{actual_end}/{total}"},
                        json.dumps(sliced),
                    )
                return HttpResponse(200, {"Content-Range": f"0-{max(0, total-1)}/{total}"}, json.dumps(rows))

            if method.upper() == "POST":
                incoming = json_body if isinstance(json_body, list) else [json_body]
                if self.drop_rows_on_upsert_table == table:
                    incoming = incoming[: max(0, len(incoming) - 1)]
                conflict_cols = [c.strip() for c in (qs.get("on_conflict", ["id"])[0]).split(",") if c.strip()]
                existing = db[table]
                for row in incoming:
                    key_tuple = tuple(row.get(c) for c in conflict_cols)
                    replaced = False
                    for idx, ex in enumerate(existing):
                        if tuple(ex.get(c) for c in conflict_cols) == key_tuple:
                            existing[idx] = dict(row)
                            replaced = True
                            break
                    if not replaced:
                        existing.append(dict(row))
                return HttpResponse(201, {}, "")

        return HttpResponse(404, {}, "Not found")


class TestSupabaseDataTransfer(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parent.parent

    def test_discover_tables_fk_order_and_pks(self) -> None:
        schemas = discover_tables_from_schemas(self.repo_root)
        names = [s.name for s in schemas]
        by_name = {s.name: s for s in schemas}

        # Parent tables MUST come before child tables
        self.assertLess(names.index("bot_users"), names.index("user_sessions"))
        self.assertLess(names.index("bot_users"), names.index("referrals"))
        self.assertLess(names.index("bot_users"), names.index("campaigns"))
        self.assertLess(names.index("escrow_admins"), names.index("escrow_deals"))

        # Composite PK and self-referencing FK detected accurately
        self.assertEqual(by_name["welcomed_users"].primary_key_cols, ["telegram_user_id", "sender_user_id"])
        self.assertIn("referred_by", by_name["bot_users"].self_ref_cols)
        self.assertEqual(by_name["escrow_used_trx_ids"].primary_key_cols, ["trx_id_norm"])
        self.assertIn("escrow_ratings", by_name)

    def test_secret_redaction_strips_all_credentials(self) -> None:
        raw = (
            f"Authorization: Bearer {OLD_KEY} | apikey={NEW_KEY} | "
            f"postgresql://postgres:MyTopSecretPass99@db.ydijmwlnhqoluceauinr.supabase.co:5432/postgres"
        )
        cleaned = redact_secrets(raw, [OLD_KEY, NEW_KEY])
        self.assertNotIn(OLD_KEY, cleaned)
        self.assertNotIn(NEW_KEY, cleaned)
        self.assertNotIn("MyTopSecretPass99", cleaned)
        self.assertIn("***REDACTED", cleaned)

    async def test_dry_run_default_performs_zero_writes_and_reports_auth_storage(self) -> None:
        old_db = {
            "bot_users": [{"owner_user_id": 101, "username": "alice", "referred_by": None}],
            "templates": [{"id": "T1", "owner_user_id": 101, "text": "hello"}],
            "app_settings": [],
        }
        new_db = {
            "bot_users": [],
            "templates": [],
            "app_settings": [],
        }
        transport = MockSupabaseHttpTransport(
            old_db=old_db,
            new_db=new_db,
            auth_users_count=7,
            storage_buckets={"avatars": [{"name": "a.jpg"}, {"name": "b.jpg"}]},
        )
        env = {
            "OLD_SUPABASE_URL": OLD_URL,
            "OLD_SUPABASE_KEY": OLD_KEY,
            "NEW_SUPABASE_URL": NEW_URL,
            "NEW_SUPABASE_KEY": NEW_KEY,
            # TRANSFER_CONFIRM intentionally omitted -> dry-run default!
        }
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("TRANSFER_CONFIRM", None)
            report = await run_transfer_from_env(transport=transport)

        self.assertTrue(report.ok)
        self.assertEqual(report.mode, "dry_run")
        # ZERO POST writes to NEW_URL!
        new_writes = [r for r in transport.requests if r["method"] == "POST" and r["url"].startswith(NEW_URL)]
        self.assertEqual(len(new_writes), 0)
        self.assertEqual(report.auth_report.get("users_detected"), 7)
        self.assertEqual(report.storage_report.get("bucket_count"), 1)
        self.assertEqual(report.storage_report["buckets"][0]["object_count"], 2)

        by_tbl = {t.table: t for t in report.tables}
        self.assertEqual(by_tbl["bot_users"].old_count, 1)
        self.assertEqual(by_tbl["escrow_deals"].status, "skipped_missing_in_old")

        # Formatted output must never leak any secret
        txt = format_report_text(report)
        self.assertNotIn(OLD_KEY, txt)
        self.assertNotIn(NEW_KEY, txt)

    async def test_live_transfer_pagination_upsert_self_fk_and_completion_marker(self) -> None:
        # 2,250 rows in templates to verify multi-page Range pagination (page_size=1000 -> 3 pages)
        many_templates = [{"id": f"T-{i:04d}", "owner_user_id": 100, "text": f"msg {i}"} for i in range(2250)]
        old_db = {
            "bot_users": [
                {"owner_user_id": 200, "username": "child_first", "referred_by": 100},
                {"owner_user_id": 100, "username": "parent_second", "referred_by": None},
            ],
            "templates": many_templates,
            "app_settings": [{"key": "plan_price", "value": {"pro": 199}}],
        }
        new_db = {
            "bot_users": [],
            "templates": [],
            "app_settings": [],
        }
        transport = MockSupabaseHttpTransport(old_db=old_db, new_db=new_db)
        env = {
            "OLD_SUPABASE_URL": OLD_URL,
            "OLD_SUPABASE_KEY": OLD_KEY,
            "NEW_SUPABASE_URL": NEW_URL,
            "NEW_SUPABASE_KEY": NEW_KEY,
            "TRANSFER_CONFIRM": "yes",
        }
        with patch.dict(os.environ, env, clear=False):
            report1 = await run_transfer_from_env(transport=transport)

        self.assertTrue(report1.ok)
        self.assertEqual(report1.mode, "live")
        self.assertEqual(len(report1.mismatches), 0)
        self.assertEqual(len(transport.new_db["templates"]), 2250)
        self.assertEqual(len(transport.new_db["bot_users"]), 2)

        # Verify Range pagination headers were sent for 3 pages on templates
        tpl_ranges = [
            r["headers"].get("Range")
            for r in transport.requests
            if r["method"] == "GET" and r["url"].startswith(f"{OLD_URL}/rest/v1/templates") and "order=" in r["url"]
        ]
        self.assertEqual(tpl_ranges, ["0-999", "1000-1999", "2000-2999"])

        # Verify 2-pass upsert for bot_users (Pass 1 nulls referred_by, Pass 2 restores referred_by=100)
        bu_posts = [
            r for r in transport.requests if r["method"] == "POST" and r["url"].startswith(f"{NEW_URL}/rest/v1/bot_users")
        ]
        self.assertEqual(len(bu_posts), 2)
        self.assertIn("on_conflict=owner_user_id", bu_posts[0]["url"])
        self.assertTrue(all(row["referred_by"] is None for row in bu_posts[0]["json_body"]))
        self.assertEqual(bu_posts[1]["json_body"][0]["referred_by"], 100)

        # Verify completion marker was recorded in NEW app_settings
        markers = [r for r in transport.new_db[COMPLETION_MARKER_TABLE] if r.get("key") == COMPLETION_MARKER_KEY]
        self.assertEqual(len(markers), 1)

        # 2nd live run MUST auto-skip because completion marker exists!
        with patch.dict(os.environ, env, clear=False):
            report2 = await run_transfer_from_env(transport=transport)
        self.assertTrue(report2.ok)
        self.assertTrue(report2.already_completed)
        self.assertEqual(report2.mode, "skipped_already_completed")

    async def test_mismatch_detection_marks_report_not_ok(self) -> None:
        old_db = {
            "bot_users": [{"owner_user_id": 1}, {"owner_user_id": 2}],
            "app_settings": [],
        }
        new_db = {
            "bot_users": [],
            "app_settings": [],
        }
        transport = MockSupabaseHttpTransport(
            old_db=old_db, new_db=new_db, drop_rows_on_upsert_table="bot_users"
        )
        transfer = SupabaseDataTransfer(
            old_url=OLD_URL, old_key=OLD_KEY, new_url=NEW_URL, new_key=NEW_KEY, transport=transport
        )
        report = await transfer.run(confirm_write=True)
        self.assertFalse(report.ok)
        self.assertTrue(any("bot_users" in m for m in report.mismatches))


if __name__ == "__main__":
    unittest.main()
