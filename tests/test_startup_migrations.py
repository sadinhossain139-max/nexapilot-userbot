from __future__ import annotations

import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from db_migrator import (
    ESCROW_REQUIRED_TABLES,
    MIGRATION_LOCK_KEY,
    discover_migrations,
    redact_db_secrets,
    run_startup_migrations,
    split_sql_statements,
)


def _pg_to_sqlite_ddl(sql: str) -> str:
    """Lightweight Postgres -> SQLite DDL normalizer for executing real migration files in unit tests."""
    s = sql.strip()
    # Skip Postgres-only PL/pgSQL functions, triggers, and DO blocks
    up = s.upper()
    if up.startswith(("CREATE OR REPLACE FUNCTION", "DROP TRIGGER", "CREATE TRIGGER", "DO $$")):
        return ""
    # Strip schema qualifier public.
    s = re.sub(r"\bpublic\.", "", s)
    # Strip Postgres type casts (e.g. ::jsonb, ::text) before type substitutions
    s = re.sub(r"::[a-zA-Z_][a-zA-Z0-9_\[\]]*", "", s)
    # Normalize Postgres types/defaults for SQLite
    s = re.sub(r"\bBIGSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", s, flags=re.IGNORECASE)
    s = re.sub(r"\bTIMESTAMPTZ\b", "TEXT", s, flags=re.IGNORECASE)
    s = re.sub(r"\bJSONB\b", "TEXT", s, flags=re.IGNORECASE)
    s = re.sub(r"\bNOW\(\)", "CURRENT_TIMESTAMP", s, flags=re.IGNORECASE)
    s = re.sub(r"\bNULLS\s+FIRST\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bNULLS\s+LAST\b", "", s, flags=re.IGNORECASE)
    if re.search(r"\bON\s+CONFLICT\b.*\bDO\s+NOTHING\b", s, flags=re.IGNORECASE | re.DOTALL):
        s = re.sub(r"^INSERT\s+INTO\b", "INSERT OR IGNORE INTO", s, flags=re.IGNORECASE)
        s = re.sub(r"\bON\s+CONFLICT\s*\([^)]*\)\s*DO\s+NOTHING\b", "", s, flags=re.IGNORECASE | re.DOTALL)
        s = re.sub(r"\bON\s+CONFLICT\s+DO\s+NOTHING\b", "", s, flags=re.IGNORECASE)
    return s


class SQLiteTestMigrationExecutor:
    """Real SQLite-backed MigrationExecutor to test fresh startup + re-run idempotency + lock lifecycle."""

    def __init__(self, db_path: str) -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self.lock_events: list[tuple[str, int]] = []

    def acquire_lock(self, lock_key: int) -> None:
        self.lock_events.append(("acquire", lock_key))

    def release_lock(self, lock_key: int) -> None:
        self.lock_events.append(("release", lock_key))

    def ensure_migrations_table(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                filename          TEXT PRIMARY KEY,
                checksum          TEXT NOT NULL,
                applied_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_verified_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                status            TEXT NOT NULL DEFAULT 'applied'
            )
            """
        )
        self._conn.commit()

    def get_recorded_migrations(self) -> dict[str, str]:
        cur = self._conn.execute("SELECT filename, checksum FROM schema_migrations")
        return {str(r[0]): str(r[1]) for r in cur.fetchall()}

    def execute_statement(self, sql: str) -> None:
        translated = _pg_to_sqlite_ddl(sql)
        if not translated:
            return
        # Handle Postgres multi-column ALTER TABLE ... ADD COLUMN IF NOT EXISTS
        if re.match(r"^ALTER\s+TABLE\s+", translated, flags=re.IGNORECASE) and "ADD COLUMN" in translated.upper():
            m = re.match(r"^ALTER\s+TABLE\s+(\w+)\s+(.*)$", translated, flags=re.IGNORECASE | re.DOTALL)
            if m:
                tbl = m.group(1)
                cur = self._conn.execute(f"PRAGMA table_info({tbl})")
                existing_cols = {row[1].lower() for row in cur.fetchall()}
                parts = re.split(r",\s*(?=ADD\s+COLUMN\b)", m.group(2), flags=re.IGNORECASE)
                for part in parts:
                    cm = re.match(
                        r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s+(.*)$",
                        part.strip(),
                        flags=re.IGNORECASE | re.DOTALL,
                    )
                    if cm and cm.group(1).lower() not in existing_cols:
                        col_name = cm.group(1)
                        col_def = re.sub(r"\s+REFERENCES\s+[^,]+", "", cm.group(2), flags=re.IGNORECASE)
                        self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_def}")
                        existing_cols.add(col_name.lower())
                self._conn.commit()
                return
        self._conn.execute(translated)
        self._conn.commit()

    def record_migration(self, filename: str, checksum: str, status: str) -> None:
        self._conn.execute(
            """
            INSERT INTO schema_migrations (filename, checksum, applied_at, last_verified_at, status)
            VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(filename) DO UPDATE SET
                checksum = excluded.checksum,
                last_verified_at = CURRENT_TIMESTAMP,
                status = excluded.status
            """,
            (filename, checksum, status),
        )
        self._conn.commit()

    def table_exists(self, table_name: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        return cur.fetchone() is not None

    def close(self) -> None:
        self._conn.close()


class TestStartupMigrations(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parent.parent

    def test_sql_splitter_handles_dollar_quotes_and_comments(self) -> None:
        schema_sql = (self.repo_root / "schema.sql").read_text(encoding="utf-8")
        stmts = split_sql_statements(schema_sql)
        self.assertGreater(len(stmts), 15)
        # Ensure DO $$ ... END $$ stayed intact as a single statement
        do_blocks = [s for s in stmts if s.upper().startswith("DO $$")]
        self.assertEqual(len(do_blocks), 1)
        self.assertIn("END $$", do_blocks[0])

    def test_discover_migrations_respects_dependency_order(self) -> None:
        discovered = [label for label, _ in discover_migrations(self.repo_root)]
        self.assertEqual(discovered[0], "000_schema.sql")
        self.assertLess(discovered.index("migrations/ai_agent.sql"), discovered.index("migrations/agent_v2.sql"))
        self.assertIn("migrations/escrow_phase1.sql", discovered)

    def test_secret_redaction_never_leaks_db_password(self) -> None:
        raw = "connection failed for postgresql://postgres:SuperSecretPass99@db.xyz.supabase.co:5432/postgres"
        redacted = redact_db_secrets(raw)
        self.assertNotIn("SuperSecretPass99", redacted)
        self.assertIn("***REDACTED***", redacted)

    async def test_fresh_db_and_second_startup_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "fresh_test.sqlite3")

            # --- Startup #1: Fresh Database ---
            exec1 = SQLiteTestMigrationExecutor(db_file)
            report1 = await run_startup_migrations(base_dir=self.repo_root, executor=exec1)

            self.assertTrue(report1.ok, f"Fresh startup failed: {report1.failures}")
            self.assertTrue(report1.escrow_ready)
            self.assertEqual(report1.missing_escrow_tables, [])
            self.assertEqual(len(report1.failures), 0)
            self.assertIn("migrations/escrow_phase1.sql", report1.applied)
            self.assertEqual(exec1.lock_events, [("acquire", MIGRATION_LOCK_KEY), ("release", MIGRATION_LOCK_KEY)])

            # Insert live rows into escrow tables to verify 2nd startup preserves data
            conn = sqlite3.connect(db_file)
            for tbl in ESCROW_REQUIRED_TABLES:
                cur = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,))
                self.assertIsNotNone(cur.fetchone(), f"Missing table after fresh migration: {tbl}")

            conn.execute(
                "INSERT INTO escrow_admins (telegram_user_id, username, bkash_number, status) VALUES (2001, 'adm1', '01711111111', 'online')"
            )
            conn.execute(
                "INSERT INTO escrow_deals (id, buyer_id, seller_id, item_description, amount, assigned_admin_id, status) "
                "VALUES ('NP-1234', 3001, 3002, 'Test Item', 5000.0, 2001, 'admin_assigned')"
            )
            conn.commit()
            conn.close()

            # --- Startup #2: Re-run on Existing Database ---
            exec2 = SQLiteTestMigrationExecutor(db_file)
            report2 = await run_startup_migrations(base_dir=self.repo_root, executor=exec2)

            self.assertTrue(report2.ok, f"Second startup failed: {report2.failures}")
            self.assertTrue(report2.escrow_ready)
            self.assertEqual(len(report2.failures), 0)
            self.assertEqual(len(report2.applied), 0)
            self.assertIn("migrations/escrow_phase1.sql", report2.verified)
            self.assertEqual(exec2.lock_events, [("acquire", MIGRATION_LOCK_KEY), ("release", MIGRATION_LOCK_KEY)])

            # Verify existing rows are 100% intact
            conn = sqlite3.connect(db_file)
            deal_row = conn.execute("SELECT id, amount, status FROM escrow_deals WHERE id='NP-1234'").fetchone()
            mig_count = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
            conn.close()
            self.assertEqual(deal_row, ("NP-1234", 5000.0, "admin_assigned"))
            self.assertGreaterEqual(mig_count, 7)

    async def test_migration_failure_does_not_crash_and_disables_escrow_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            mig_dir = tmp_path / "migrations"
            mig_dir.mkdir()
            (mig_dir / "broken.sql").write_text("CREATE TABLE broken_syntax ((;", encoding="utf-8")

            db_file = str(tmp_path / "broken_test.sqlite3")
            ex = SQLiteTestMigrationExecutor(db_file)
            report = await run_startup_migrations(base_dir=tmp_path, executor=ex)

            # App does NOT crash; failure is cleanly recorded; lock is released; escrow_ready is False
            self.assertFalse(report.ok)
            self.assertFalse(report.escrow_ready)
            self.assertEqual(len(report.missing_escrow_tables), len(ESCROW_REQUIRED_TABLES))
            self.assertEqual(len(report.failures), 1)
            self.assertEqual(report.failures[0].filename, "migrations/broken.sql")
            self.assertEqual(report.failures[0].statement_index, 1)
            self.assertEqual(ex.lock_events, [("acquire", MIGRATION_LOCK_KEY), ("release", MIGRATION_LOCK_KEY)])


if __name__ == "__main__":
    unittest.main()
