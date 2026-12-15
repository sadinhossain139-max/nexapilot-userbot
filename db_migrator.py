from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger("nexapilot.migrations")

# Fixed 64-bit PostgreSQL advisory lock key dedicated to NexaPilot startup migrations
MIGRATION_LOCK_KEY = 784512093412

# Required Phase 1 Escrow & Group Management tables (must ALL exist before enabling Escrow)
ESCROW_REQUIRED_TABLES: tuple[str, ...] = (
    "escrow_admins",
    "escrow_deals",
    "escrow_used_trx_ids",
    "group_warnings",
    "group_mutes",
    "group_bans",
    "scammer_registry",
    "escrow_audit_logs",
)

# Required Per-Group Smart Agent tables
GROUP_AGENT_REQUIRED_TABLES: tuple[str, ...] = (
    "group_agent_profiles",
    "group_agent_rule_versions",
)

# Required Group Onboarding, Plans & Control Panel tables
GROUP_PANEL_REQUIRED_TABLES: tuple[str, ...] = (
    "group_plan_catalogue",
    "group_subscriptions",
    "group_billing_payments",
    "group_onboarding_states",
    "group_panel_permissions",
)

# Deterministic order for existing migrations (respects FK/ALTER TABLE dependencies)
LEGACY_MIGRATION_ORDER: tuple[str, ...] = (
    "monetization.sql",
    "admin_panel.sql",
    "ai_agent.sql",
    "agent_v2.sql",
    "agent_jobs.sql",
    "escrow_phase1.sql",
    "escrow_phase2.sql",
    "escrow_group_only.sql",
    "escrow_ai_first.sql",
    "group_agent_brain.sql",
    "group_admin_sync.sql",
    "group_onboarding_panel.sql",
)

SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS public.schema_migrations (
    filename          TEXT PRIMARY KEY,
    checksum          TEXT NOT NULL,
    applied_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_verified_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status            TEXT NOT NULL DEFAULT 'applied'
);
""".strip()

_URL_SECRET_RE = re.compile(r"(postgres(?:ql)?://[^:\s/@]+:)([^@\s/]+)(@)", re.IGNORECASE)
_DOLLAR_TAG_RE = re.compile(r"^\$[A-Za-z_][A-Za-z0-9_]*\$|^\$\$")


def redact_db_secrets(text: str) -> str:
    """Ensure database passwords/credentials NEVER appear in logs or error messages."""
    if not text:
        return ""
    return _URL_SECRET_RE.sub(r"\1***REDACTED***\3", str(text))


def get_database_dsn_from_env() -> str:
    """Read Postgres connection string strictly from environment variables (never hardcoded)."""
    for var in ("DATABASE_URL", "SUPABASE_DB_URL", "POSTGRES_URL"):
        val = os.environ.get(var, "").strip()
        if val:
            return val
    return ""


def discover_migrations(base_dir: Path) -> list[tuple[str, Path]]:
    """
    Return all SQL migrations in deterministic dependency order:
      1. schema.sql (base schema, if present at repo root)
      2. Ordered legacy files in migrations/
      3. Any additional/future migrations/*.sql sorted alphabetically
    """
    ordered: list[tuple[str, Path]] = []
    seen: set[str] = set()

    base_schema = base_dir / "schema.sql"
    if base_schema.is_file():
        ordered.append(("000_schema.sql", base_schema))
        seen.add("schema.sql")

    mig_dir = base_dir / "migrations"
    if mig_dir.is_dir():
        for name in LEGACY_MIGRATION_ORDER:
            p = mig_dir / name
            if p.is_file():
                ordered.append((f"migrations/{name}", p))
                seen.add(name)
        for p in sorted(mig_dir.glob("*.sql"), key=lambda x: x.name.lower()):
            if p.name not in seen:
                ordered.append((f"migrations/{p.name}", p))
                seen.add(p.name)

    return ordered


def split_sql_statements(sql: str) -> list[str]:
    """
    Split a PostgreSQL script into executable statements while preserving:
    - Single-quoted string literals ('...') and escaped quotes ('')
    - Double-quoted identifiers ("...")
    - Line comments (-- ...) and block comments (/* ... */)
    - Dollar-quoted PL/pgSQL blocks ($$ ... $$ and $tag$ ... $tag$)
    """
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    dollar_tag: str | None = None

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                buf.append("\n")
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue

        if dollar_tag is not None:
            if sql.startswith(dollar_tag, i):
                buf.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
            else:
                buf.append(ch)
                i += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "'" and nxt == "'":
                buf.append(nxt)
                i += 2
            elif ch == "'":
                in_single = False
                i += 1
            else:
                i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"' and nxt == '"':
                buf.append(nxt)
                i += 2
            elif ch == '"':
                in_double = False
                i += 1
            else:
                i += 1
            continue

        # Not inside any literal/comment
        if ch == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "$":
            m = _DOLLAR_TAG_RE.match(sql[i:])
            if m:
                dollar_tag = m.group(0)
                buf.append(dollar_tag)
                i += len(dollar_tag)
                continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


@dataclass
class MigrationFailure:
    filename: str
    statement_index: int
    statement_preview: str
    error: str


@dataclass
class MigrationReport:
    ok: bool = False
    mode: str = "none"  # "postgres" | "probe_only" | "custom"
    applied: list[str] = field(default_factory=list)
    verified: list[str] = field(default_factory=list)
    failures: list[MigrationFailure] = field(default_factory=list)
    escrow_ready: bool = False
    group_agent_ready: bool = False
    missing_escrow_tables: list[str] = field(default_factory=list)
    message: str = ""

    def to_health_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "applied_count": len(self.applied),
            "verified_count": len(self.verified),
            "failed_count": len(self.failures),
            "escrow_ready": self.escrow_ready,
            "group_agent_ready": self.group_agent_ready,
            "missing_escrow_tables": list(self.missing_escrow_tables),
            "message": self.message,
        }


class MigrationExecutor(Protocol):
    """Protocol implemented by PostgresMigrationExecutor (production) and test executors."""

    def acquire_lock(self, lock_key: int) -> None: ...
    def release_lock(self, lock_key: int) -> None: ...
    def ensure_migrations_table(self) -> None: ...
    def get_recorded_migrations(self) -> dict[str, str]: ...
    def execute_statement(self, sql: str) -> None: ...
    def record_migration(self, filename: str, checksum: str, status: str) -> None: ...
    def table_exists(self, table_name: str) -> bool: ...
    def close(self) -> None: ...


class PostgresMigrationExecutor:
    """Direct PostgreSQL migration executor using psycopg3 with session-level advisory locks."""

    def __init__(self, dsn: str, *, connect_timeout: int = 10) -> None:
        import psycopg

        self._conn = psycopg.connect(dsn, autocommit=True, connect_timeout=connect_timeout)

    def acquire_lock(self, lock_key: int) -> None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (int(lock_key),))

    def release_lock(self, lock_key: int) -> None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (int(lock_key),))

    def ensure_migrations_table(self) -> None:
        with self._conn.cursor() as cur:
            cur.execute(SCHEMA_MIGRATIONS_DDL)

    def get_recorded_migrations(self) -> dict[str, str]:
        with self._conn.cursor() as cur:
            cur.execute("SELECT filename, checksum FROM public.schema_migrations")
            return {str(r[0]): str(r[1]) for r in cur.fetchall()}

    def execute_statement(self, sql: str) -> None:
        with self._conn.cursor() as cur:
            cur.execute(sql)

    def record_migration(self, filename: str, checksum: str, status: str) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.schema_migrations (filename, checksum, applied_at, last_verified_at, status)
                VALUES (%s, %s, NOW(), NOW(), %s)
                ON CONFLICT (filename) DO UPDATE
                SET checksum = EXCLUDED.checksum,
                    last_verified_at = NOW(),
                    status = EXCLUDED.status
                """,
                (filename, checksum, status),
            )

    def table_exists(self, table_name: str) -> bool:
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = %s
                )
                """,
                (table_name,),
            )
            row = cur.fetchone()
            return bool(row and row[0])

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass


def _run_migrations_sync(
    *,
    base_dir: Path,
    executor: MigrationExecutor,
    mode: str = "postgres",
) -> MigrationReport:
    report = MigrationReport(mode=mode)
    lock_acquired = False
    try:
        executor.acquire_lock(MIGRATION_LOCK_KEY)
        lock_acquired = True
        executor.ensure_migrations_table()
        recorded = executor.get_recorded_migrations()
        files = discover_migrations(base_dir)

        for label, path in files:
            raw_sql = path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(raw_sql.encode("utf-8")).hexdigest()
            already_recorded = label in recorded
            stmts = split_sql_statements(raw_sql)
            file_failed = False

            for idx, stmt in enumerate(stmts, start=1):
                try:
                    executor.execute_statement(stmt)
                except Exception as exc:
                    file_failed = True
                    preview = " ".join(stmt.split())[:180]
                    err_clean = redact_db_secrets(str(exc))
                    report.failures.append(
                        MigrationFailure(
                            filename=label,
                            statement_index=idx,
                            statement_preview=preview,
                            error=err_clean,
                        )
                    )
                    logger.error(
                        "[MIGRATIONS] FAILED file=%s stmt=#%d error=%s | sql=%s",
                        label,
                        idx,
                        err_clean,
                        preview,
                    )
                    break

            if not file_failed:
                executor.record_migration(label, checksum, "applied")
                if already_recorded and recorded.get(label) == checksum:
                    report.verified.append(label)
                else:
                    report.applied.append(label)

        missing = [t for t in ESCROW_REQUIRED_TABLES if not executor.table_exists(t)]
        missing_agent = [t for t in GROUP_AGENT_REQUIRED_TABLES if not executor.table_exists(t)]
        report.missing_escrow_tables = missing
        report.escrow_ready = len(missing) == 0
        report.group_agent_ready = len(missing_agent) == 0
        report.ok = len(report.failures) == 0
        if report.ok and report.escrow_ready:
            report.message = (
                f"All migrations ready (applied={len(report.applied)}, verified={len(report.verified)}, "
                f"escrow_tables={len(ESCROW_REQUIRED_TABLES)}/{len(ESCROW_REQUIRED_TABLES)})."
            )
            logger.info("[MIGRATIONS] OK: %s ESCROW_READY=true", report.message)
        else:
            report.message = (
                f"Migrations finished with issues (failures={len(report.failures)}, "
                f"missing_escrow_tables={missing})."
            )
            logger.warning("[MIGRATIONS] DEGRADED: %s ESCROW_READY=%s", report.message, str(report.escrow_ready).lower())
    except Exception as exc:
        err_clean = redact_db_secrets(str(exc))
        report.ok = False
        report.escrow_ready = False
        report.failures.append(
            MigrationFailure(
                filename="<bootstrap>",
                statement_index=0,
                statement_preview="",
                error=err_clean,
            )
        )
        report.message = f"Migration bootstrap failed: {err_clean}"
        logger.error("[MIGRATIONS] ERROR: %s ESCROW_READY=false", err_clean)
    finally:
        if lock_acquired:
            try:
                executor.release_lock(MIGRATION_LOCK_KEY)
            except Exception as exc:
                logger.debug("[MIGRATIONS] Advisory unlock warning: %s", redact_db_secrets(str(exc)))
        try:
            executor.close()
        except Exception as exc:
            logger.debug("[MIGRATIONS] Close warning: %s", redact_db_secrets(str(exc)))
    return report


async def probe_escrow_tables_via_supabase(db_store: Any) -> tuple[bool, list[str]]:
    """Verify all 8 required escrow tables exist using the existing Supabase REST client."""
    if db_store is None or getattr(db_store, "_client", None) is None:
        return False, list(ESCROW_REQUIRED_TABLES)
    missing: list[str] = []
    for tbl in ESCROW_REQUIRED_TABLES:
        try:
            await db_store._run(
                lambda t=tbl: db_store._client.table(t).select("*").limit(1).execute()
            )
        except Exception:
            missing.append(tbl)
    return len(missing) == 0, missing


async def run_startup_migrations(
    *,
    base_dir: Path,
    db_store: Any = None,
    executor: MigrationExecutor | None = None,
) -> MigrationReport:
    """
    Run idempotent startup SQL migrations automatically and verify Escrow schema readiness.
    - Never crashes the app on failure; logs exact file/statement/error with credentials redacted.
    - Sets report.escrow_ready=False if any required escrow table is missing so Escrow disables safely.
    """
    if executor is not None:
        return await asyncio.to_thread(
            _run_migrations_sync, base_dir=base_dir, executor=executor, mode="custom"
        )

    dsn = get_database_dsn_from_env()
    if dsn:
        try:
            pg_exec = await asyncio.to_thread(PostgresMigrationExecutor, dsn)
        except Exception as exc:
            err_clean = redact_db_secrets(str(exc))
            logger.error(
                "[MIGRATIONS] Could not connect to Postgres via DATABASE_URL/SUPABASE_DB_URL: %s",
                err_clean,
            )
            escrow_ok, missing = await probe_escrow_tables_via_supabase(db_store)
            return MigrationReport(
                ok=False,
                mode="probe_only",
                failures=[
                    MigrationFailure(
                        filename="<connection>",
                        statement_index=0,
                        statement_preview="",
                        error=err_clean,
                    )
                ],
                escrow_ready=escrow_ok,
                missing_escrow_tables=missing,
                message=f"Postgres connection failed ({err_clean}); fallback table probe escrow_ready={escrow_ok}.",
            )
        return await asyncio.to_thread(
            _run_migrations_sync, base_dir=base_dir, executor=pg_exec, mode="postgres"
        )

    # No direct Postgres DSN configured — probe existing Supabase tables safely without crashing
    logger.warning(
        "[MIGRATIONS] DATABASE_URL / SUPABASE_DB_URL is not set; skipping DDL auto-migration and probing existing tables."
    )
    escrow_ok, missing = await probe_escrow_tables_via_supabase(db_store)
    report = MigrationReport(
        ok=escrow_ok,
        mode="probe_only",
        escrow_ready=escrow_ok,
        missing_escrow_tables=missing,
        message=(
            "DATABASE_URL not set; all escrow tables already exist."
            if escrow_ok
            else f"DATABASE_URL not set and {len(missing)} escrow table(s) missing: {', '.join(missing)}. Set DATABASE_URL to enable auto-migration."
        ),
    )
    if escrow_ok:
        logger.info("[MIGRATIONS] PROBE OK: ESCROW_READY=true")
    else:
        logger.warning("[MIGRATIONS] PROBE INCOMPLETE: %s ESCROW_READY=false", report.message)
    return report
