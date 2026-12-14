from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol

# Ensure repo root is importable when invoked as `python3 tools/transfer_supabase.py`
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from db_migrator import discover_migrations, redact_db_secrets, run_startup_migrations

logger = logging.getLogger("nexapilot.data_transfer")

PAGE_SIZE = 1000
UPSERT_BATCH_SIZE = 500
COMPLETION_MARKER_TABLE = "app_settings"
COMPLETION_MARKER_KEY = "data_transfer_completed_v1"

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)([^\s\"',;]+)", re.IGNORECASE)
_APIKEY_RE = re.compile(r"((?:apikey|api_key|service_role|supabase_key)\s*[=:]\s*)([^\s\"',;]+)", re.IGNORECASE)
_SB_SECRET_RE = re.compile(r"\bsb_(?:secret|publishable)_[A-Za-z0-9_-]{8,}\b")

_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:public\.)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\((.*?)\)\s*;",
    re.IGNORECASE | re.DOTALL,
)
_ALTER_REF_RE = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:public\.)?([a-zA-Z_][a-zA-Z0-9_]*)\b(.*?);",
    re.IGNORECASE | re.DOTALL,
)
_REF_RE = re.compile(r"\bREFERENCES\s+(?:public\.)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", re.IGNORECASE)
_TABLE_PK_RE = re.compile(r"\bPRIMARY\s+KEY\s*\(([^)]+)\)", re.IGNORECASE)
_COL_PK_RE = re.compile(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s+[^\n,]*?\bPRIMARY\s+KEY\b", re.IGNORECASE | re.MULTILINE)
_SELF_REF_COL_RE = re.compile(
    r"(?:ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?)?([a-zA-Z_][a-zA-Z0-9_]*)\s+[^,;]*?\bREFERENCES\s+(?:public\.)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\(",
    re.IGNORECASE,
)


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact Postgres passwords, JWTs, Bearer tokens, Supabase keys, and explicit secret values."""
    out = redact_db_secrets(str(text or ""))
    out = _JWT_RE.sub("***REDACTED_JWT***", out)
    out = _SB_SECRET_RE.sub("***REDACTED_KEY***", out)
    out = _BEARER_RE.sub(r"\1***REDACTED***", out)
    out = _APIKEY_RE.sub(r"\1***REDACTED***", out)
    for sec in extra_secrets:
        s = str(sec or "").strip()
        if len(s) >= 6:
            out = out.replace(s, "***REDACTED***")
    return out


@dataclass
class HttpResponse:
    status_code: int
    headers: dict[str, str]
    text: str

    def json(self) -> Any:
        if not self.text or not self.text.strip():
            return None
        return json.loads(self.text)

    def header(self, name: str) -> str:
        low = name.lower()
        for k, v in self.headers.items():
            if k.lower() == low:
                return v
        return ""


class HttpTransport(Protocol):
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        timeout: float = 30.0,
    ) -> HttpResponse: ...


class DefaultHttpTransport:
    """Uses httpx.AsyncClient when installed (production), falling back cleanly to stdlib urllib."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        timeout: float = 30.0,
    ) -> HttpResponse:
        try:
            import httpx  # type: ignore

            async with httpx.AsyncClient(timeout=timeout) as client:
                r = await client.request(method, url, headers=headers, json=json_body)
                return HttpResponse(status_code=r.status_code, headers=dict(r.headers), text=r.text)
        except ModuleNotFoundError:
            return await asyncio.to_thread(self._urllib_request, method, url, headers or {}, json_body, timeout)

    @staticmethod
    def _urllib_request(
        method: str, url: str, headers: dict[str, str], json_body: Any, timeout: float
    ) -> HttpResponse:
        data: bytes | None = None
        req_headers = dict(headers)
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return HttpResponse(status_code=int(resp.status), headers=dict(resp.headers.items()), text=body)
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", errors="replace")
            return HttpResponse(status_code=int(err.code), headers=dict(err.headers.items()), text=body)


@dataclass
class TableSchema:
    name: str
    primary_key_cols: list[str]
    references: set[str] = field(default_factory=set)
    self_ref_cols: list[str] = field(default_factory=list)
    has_serial_id: bool = False
    source_file: str = ""


def discover_tables_from_schemas(base_dir: Path | None = None) -> list[TableSchema]:
    """
    Discover all public tables from schema.sql + migrations/*.sql and topologically sort
    them in foreign-key-safe order (parents before children).
    """
    root = base_dir or _REPO_ROOT
    migrations = discover_migrations(root)
    tables: dict[str, TableSchema] = {}

    for rel_name, path in migrations:
        sql = path.read_text(encoding="utf-8")
        # Strip -- single-line comments to avoid matching commented DDL
        cleaned = re.sub(r"--[^\n]*", "", sql)

        for m in _CREATE_TABLE_RE.finditer(cleaned):
            tname = m.group(1).strip().lower()
            body = m.group(2)
            if tname == "schema_migrations":
                continue

            pk_cols: list[str] = []
            m_tpk = _TABLE_PK_RE.search(body)
            if m_tpk:
                pk_cols = [c.strip().strip('"').lower() for c in m_tpk.group(1).split(",") if c.strip()]
            else:
                m_cpk = _COL_PK_RE.search(body)
                if m_cpk:
                    pk_cols = [m_cpk.group(1).strip().lower()]

            refs = {r.strip().lower() for r in _REF_RE.findall(body)}
            self_cols: list[str] = []
            for sm in _SELF_REF_COL_RE.finditer(body):
                if sm.group(2).strip().lower() == tname:
                    col = sm.group(1).strip().lower()
                    if col not in self_cols:
                        self_cols.append(col)
            refs.discard(tname)

            has_serial = bool(re.search(r"\b(?:BIG)?SERIAL\b", body, re.IGNORECASE))
            if tname not in tables:
                tables[tname] = TableSchema(
                    name=tname,
                    primary_key_cols=pk_cols or ["id"],
                    references=refs,
                    self_ref_cols=self_cols,
                    has_serial_id=has_serial,
                    source_file=rel_name,
                )
            else:
                tables[tname].references.update(refs)
                for c in self_cols:
                    if c not in tables[tname].self_ref_cols:
                        tables[tname].self_ref_cols.append(c)

        # Also inspect ALTER TABLE ... ADD COLUMN ... REFERENCES ...
        for am in _ALTER_REF_RE.finditer(cleaned):
            tname = am.group(1).strip().lower()
            alter_body = am.group(2)
            if tname not in tables:
                continue
            for sm in _SELF_REF_COL_RE.finditer(alter_body):
                col = sm.group(1).strip().lower()
                ref_tbl = sm.group(2).strip().lower()
                if ref_tbl == tname:
                    if col not in tables[tname].self_ref_cols:
                        tables[tname].self_ref_cols.append(col)
                else:
                    tables[tname].references.add(ref_tbl)

    # Topological sort (Kahn's algorithm) preserving discovery order as tie-breaker
    discovery_order = list(tables.keys())
    in_degree: dict[str, int] = {t: 0 for t in discovery_order}
    dependents: dict[str, list[str]] = {t: [] for t in discovery_order}

    for t in discovery_order:
        for parent in tables[t].references:
            if parent in tables and parent != t:
                in_degree[t] += 1
                dependents[parent].append(t)

    ready = [t for t in discovery_order if in_degree[t] == 0]
    ordered_names: list[str] = []
    while ready:
        curr = ready.pop(0)
        ordered_names.append(curr)
        for child in dependents[curr]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                ready.append(child)

    # Append any remaining (defensive against cycles)
    for t in discovery_order:
        if t not in ordered_names:
            ordered_names.append(t)

    return [tables[t] for t in ordered_names]


def _parse_content_range_total(header_val: str) -> int | None:
    """Parse PostgREST Content-Range header like '0-0/42' or '*/0' -> 42 or 0."""
    if not header_val or "/" not in header_val:
        return None
    tail = header_val.rsplit("/", 1)[-1].strip()
    if tail.isdigit():
        return int(tail)
    return None


def _is_missing_table_response(resp: HttpResponse) -> bool:
    if resp.status_code == 404:
        return True
    if resp.status_code in (400, 404) and any(
        tok in resp.text for tok in ("PGRST205", "42P01", "Could not find the table", "does not exist")
    ):
        return True
    return False


@dataclass
class TableTransferResult:
    table: str
    status: str  # "dry_run" | "transferred" | "skipped_missing_in_old" | "missing_in_new" | "error"
    old_count: int | None = None
    new_count_before: int | None = None
    new_count_after: int | None = None
    rows_upserted: int = 0
    error: str | None = None


@dataclass
class TransferReport:
    ok: bool = True
    mode: str = "dry_run"  # "dry_run" | "live" | "skipped_already_completed"
    already_completed: bool = False
    tables: list[TableTransferResult] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    auth_report: dict[str, Any] = field(default_factory=dict)
    storage_report: dict[str, Any] = field(default_factory=dict)
    migration_ran: bool = False
    message: str = ""

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "already_completed": self.already_completed,
            "migration_ran": self.migration_ran,
            "mismatches": list(self.mismatches),
            "total_old_rows": sum(t.old_count or 0 for t in self.tables),
            "total_upserted_rows": sum(t.rows_upserted for t in self.tables),
            "tables": [
                {
                    "table": t.table,
                    "status": t.status,
                    "old_count": t.old_count,
                    "new_count_before": t.new_count_before,
                    "new_count_after": t.new_count_after,
                    "rows_upserted": t.rows_upserted,
                    "error": t.error,
                }
                for t in self.tables
            ],
            "auth": self.auth_report,
            "storage": self.storage_report,
            "message": self.message,
        }


class SupabaseDataTransfer:
    """
    Safe, idempotent one-time data transfer from OLD Supabase to NEW Supabase.
    - Default mode is DRY-RUN (counts only, ZERO writes).
    - Real writes require confirm_write=True (sourced ONLY from TRANSFER_CONFIRM=yes).
    - NEVER deletes any old data. NEVER logs or prints any secret.
    """

    def __init__(
        self,
        *,
        old_url: str,
        old_key: str,
        new_url: str,
        new_key: str,
        new_database_url: str = "",
        base_dir: Path | None = None,
        transport: HttpTransport | None = None,
        page_size: int = PAGE_SIZE,
        upsert_batch_size: int = UPSERT_BATCH_SIZE,
    ) -> None:
        self.old_url = old_url.strip().rstrip("/")
        self.old_key = old_key.strip()
        self.new_url = new_url.strip().rstrip("/")
        self.new_key = new_key.strip()
        self.new_database_url = new_database_url.strip()
        self.base_dir = base_dir or _REPO_ROOT
        self.transport: HttpTransport = transport or DefaultHttpTransport()
        self.page_size = max(1, int(page_size))
        self.upsert_batch_size = max(1, int(upsert_batch_size))
        self._secrets = [self.old_key, self.new_key, self.new_database_url]

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self._secrets)

    def _rest_headers(self, key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
        }
        if extra:
            h.update(extra)
        return h

    async def _get_table_count(self, base_url: str, key: str, table: str) -> tuple[int | None, bool, str | None]:
        """Return (count, exists, error_msg) using PostgREST Range: 0-0 + Prefer: count=exact."""
        url = f"{base_url}/rest/v1/{urllib.parse.quote(table)}?select=*"
        resp = await self.transport.request(
            "GET",
            url,
            headers=self._rest_headers(
                key,
                {"Range": "0-0", "Range-Unit": "items", "Prefer": "count=exact"},
            ),
        )
        if _is_missing_table_response(resp):
            return None, False, None
        if resp.status_code == 416:
            total = _parse_content_range_total(resp.header("Content-Range"))
            return (total if total is not None else 0), True, None
        if resp.status_code not in (200, 206):
            return None, True, self._redact(f"HTTP {resp.status_code}: {resp.text[:240]}")
        total = _parse_content_range_total(resp.header("Content-Range"))
        if total is None:
            data = resp.json()
            total = len(data) if isinstance(data, list) else 0
        return total, True, None

    async def _fetch_all_rows(self, table: str, order_col: str) -> tuple[list[dict[str, Any]], bool, str | None]:
        """Paginated PostgREST read (Range headers, page_size=1000) from OLD Supabase."""
        all_rows: list[dict[str, Any]] = []
        offset = 0
        order_param = urllib.parse.quote(f"{order_col}.asc")

        while True:
            end = offset + self.page_size - 1
            url = f"{self.old_url}/rest/v1/{urllib.parse.quote(table)}?select=*&order={order_param}"
            resp = await self.transport.request(
                "GET",
                url,
                headers=self._rest_headers(
                    self.old_key,
                    {"Range": f"{offset}-{end}", "Range-Unit": "items", "Prefer": "count=exact"},
                ),
            )
            if _is_missing_table_response(resp):
                return [], False, None
            if resp.status_code == 416:
                break
            if resp.status_code not in (200, 206):
                return all_rows, True, self._redact(f"Read HTTP {resp.status_code}: {resp.text[:240]}")
            batch = resp.json()
            if not isinstance(batch, list) or not batch:
                break
            all_rows.extend(batch)
            if len(batch) < self.page_size:
                break
            offset += self.page_size
        return all_rows, True, None

    async def _upsert_rows(self, schema: TableSchema, rows: list[dict[str, Any]]) -> tuple[int, str | None]:
        """Upsert rows into NEW Supabase preserving IDs; 2-pass for self-referencing FK columns."""
        if not rows:
            return 0, None

        on_conflict = urllib.parse.quote(",".join(schema.primary_key_cols))
        url = f"{self.new_url}/rest/v1/{urllib.parse.quote(schema.name)}?on_conflict={on_conflict}"
        headers = self._rest_headers(
            self.new_key,
            {
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal",
            },
        )

        async def _send_batches(payload_rows: list[dict[str, Any]]) -> str | None:
            for i in range(0, len(payload_rows), self.upsert_batch_size):
                chunk = payload_rows[i : i + self.upsert_batch_size]
                resp = await self.transport.request("POST", url, headers=headers, json_body=chunk)
                if resp.status_code not in (200, 201, 204):
                    return self._redact(f"Upsert HTTP {resp.status_code}: {resp.text[:260]}")
            return None

        if schema.self_ref_cols:
            # Pass 1: null out self-FK cols so all parent rows exist first
            pass1 = []
            pass2 = []
            for r in rows:
                has_self_val = any(r.get(c) is not None for c in schema.self_ref_cols)
                if has_self_val:
                    r1 = dict(r)
                    for c in schema.self_ref_cols:
                        r1[c] = None
                    pass1.append(r1)
                    pass2.append(r)
                else:
                    pass1.append(r)
            err = await _send_batches(pass1)
            if err:
                return 0, err
            if pass2:
                err2 = await _send_batches(pass2)
                if err2:
                    return 0, err2
            return len(rows), None

        err = await _send_batches(rows)
        if err:
            return 0, err
        return len(rows), None

    async def check_completion_marker(self) -> dict[str, Any] | None:
        """Check if data_transfer_completed_v1 already exists in NEW Supabase app_settings."""
        url = (
            f"{self.new_url}/rest/v1/{COMPLETION_MARKER_TABLE}"
            f"?key=eq.{urllib.parse.quote(COMPLETION_MARKER_KEY)}&select=key,value,updated_at&limit=1"
        )
        resp = await self.transport.request("GET", url, headers=self._rest_headers(self.new_key))
        if resp.status_code != 200:
            return None
        data = resp.json()
        if isinstance(data, list) and data:
            return data[0]
        return None

    async def write_completion_marker(self, report: TransferReport) -> bool:
        """Record one-time completion marker in NEW Supabase app_settings (no secrets)."""
        url = f"{self.new_url}/rest/v1/{COMPLETION_MARKER_TABLE}?on_conflict=key"
        target_host = urllib.parse.urlparse(self.new_url).hostname or ""
        payload = [
            {
                "key": COMPLETION_MARKER_KEY,
                "value": {
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "target_host": target_host,
                    "tables_transferred": sum(1 for t in report.tables if t.status == "transferred"),
                    "total_rows_transferred": sum(t.rows_upserted for t in report.tables),
                },
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
        resp = await self.transport.request(
            "POST",
            url,
            headers=self._rest_headers(
                self.new_key,
                {"Content-Type": "application/json", "Prefer": "resolution=merge-duplicates,return=minimal"},
            ),
            json_body=payload,
        )
        return resp.status_code in (200, 201, 204)

    async def inspect_auth_and_storage(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Detect & report Auth users and Storage buckets/object counts on OLD Supabase (read-only)."""
        auth_info: dict[str, Any] = {"accessible": False, "note": "Password migration is NOT performed."}
        try:
            a_resp = await self.transport.request(
                "GET",
                f"{self.old_url}/auth/v1/admin/users?page=1&per_page=1",
                headers=self._rest_headers(self.old_key),
            )
            if a_resp.status_code == 200:
                body = a_resp.json()
                users = body.get("users", []) if isinstance(body, dict) else (body if isinstance(body, list) else [])
                total_hdr = a_resp.header("X-Total-Count")
                auth_info = {
                    "accessible": True,
                    "users_detected": int(total_hdr) if total_hdr.isdigit() else len(users),
                    "note": "Detected only — password/auth migration is NOT attempted.",
                }
            else:
                auth_info["status_code"] = a_resp.status_code
        except Exception as exc:
            auth_info["error"] = self._redact(str(exc))

        storage_info: dict[str, Any] = {"accessible": False, "buckets": []}
        try:
            b_resp = await self.transport.request(
                "GET",
                f"{self.old_url}/storage/v1/bucket",
                headers=self._rest_headers(self.old_key),
            )
            if b_resp.status_code == 200:
                buckets = b_resp.json() or []
                bucket_summaries: list[dict[str, Any]] = []
                for b in buckets:
                    bid = str(b.get("id") or b.get("name") or "")
                    if not bid:
                        continue
                    obj_count: int | None = None
                    try:
                        o_resp = await self.transport.request(
                            "POST",
                            f"{self.old_url}/storage/v1/object/list/{urllib.parse.quote(bid)}",
                            headers=self._rest_headers(self.old_key, {"Content-Type": "application/json"}),
                            json_body={"prefix": "", "limit": 1000, "offset": 0},
                        )
                        if o_resp.status_code == 200:
                            objs = o_resp.json() or []
                            obj_count = len(objs) if isinstance(objs, list) else 0
                    except Exception:
                        obj_count = None
                    bucket_summaries.append(
                        {"id": bid, "public": bool(b.get("public")), "object_count": obj_count}
                    )
                storage_info = {"accessible": True, "bucket_count": len(bucket_summaries), "buckets": bucket_summaries}
            else:
                storage_info["status_code"] = b_resp.status_code
        except Exception as exc:
            storage_info["error"] = self._redact(str(exc))

        return auth_info, storage_info

    async def run(
        self,
        *,
        confirm_write: bool = False,
        respect_completion_marker: bool = True,
    ) -> TransferReport:
        """
        Execute dry-run (default) or live transfer (ONLY when confirm_write=True).
        Never modifies or deletes anything in OLD Supabase.
        """
        report = TransferReport(mode="live" if confirm_write else "dry_run")

        if confirm_write and respect_completion_marker:
            marker = await self.check_completion_marker()
            if marker is not None:
                report.mode = "skipped_already_completed"
                report.already_completed = True
                report.ok = True
                report.message = "Data transfer already completed previously (completion marker present)."
                logger.info("[DATA_TRANSFER] %s", report.message)
                return report

        # Ensure schema exists in NEW project when NEW_DATABASE_URL is provided
        if confirm_write and self.new_database_url:
            try:
                mig_rep = await run_startup_migrations(base_dir=self.base_dir, dsn=self.new_database_url)
                report.migration_ran = True
                logger.info("[DATA_TRANSFER] New DB schema migrator finished: ok=%s", mig_rep.ok)
            except Exception as exc:
                logger.warning("[DATA_TRANSFER] New DB migrator warning: %s", self._redact(str(exc)))

        schemas = discover_tables_from_schemas(self.base_dir)
        report.auth_report, report.storage_report = await self.inspect_auth_and_storage()

        for schema in schemas:
            old_cnt, old_exists, old_err = await self._get_table_count(self.old_url, self.old_key, schema.name)
            if not old_exists:
                report.tables.append(
                    TableTransferResult(table=schema.name, status="skipped_missing_in_old", old_count=None)
                )
                continue
            if old_err:
                report.ok = False
                report.tables.append(
                    TableTransferResult(table=schema.name, status="error", old_count=old_cnt, error=old_err)
                )
                continue

            new_before, new_exists, new_err = await self._get_table_count(self.new_url, self.new_key, schema.name)
            if not new_exists:
                if confirm_write:
                    report.ok = False
                    report.mismatches.append(f"{schema.name}: missing in NEW database")
                report.tables.append(
                    TableTransferResult(
                        table=schema.name,
                        status="missing_in_new",
                        old_count=old_cnt,
                        new_count_before=None,
                        new_count_after=None,
                    )
                )
                continue
            if new_err:
                report.ok = False
                report.tables.append(
                    TableTransferResult(
                        table=schema.name,
                        status="error",
                        old_count=old_cnt,
                        new_count_before=new_before,
                        error=new_err,
                    )
                )
                continue

            if not confirm_write:
                report.tables.append(
                    TableTransferResult(
                        table=schema.name,
                        status="dry_run",
                        old_count=old_cnt,
                        new_count_before=new_before,
                        new_count_after=new_before,
                    )
                )
                continue

            # Live transfer: paginated read from OLD -> FK-safe idempotent upsert into NEW
            order_col = schema.primary_key_cols[0]
            rows, _, fetch_err = await self._fetch_all_rows(schema.name, order_col=order_col)
            if fetch_err:
                report.ok = False
                report.tables.append(
                    TableTransferResult(
                        table=schema.name,
                        status="error",
                        old_count=old_cnt,
                        new_count_before=new_before,
                        error=fetch_err,
                    )
                )
                continue

            upserted, up_err = await self._upsert_rows(schema, rows)
            if up_err:
                report.ok = False
                report.tables.append(
                    TableTransferResult(
                        table=schema.name,
                        status="error",
                        old_count=old_cnt,
                        new_count_before=new_before,
                        rows_upserted=upserted,
                        error=up_err,
                    )
                )
                continue

            new_after, _, _ = await self._get_table_count(self.new_url, self.new_key, schema.name)
            if (old_cnt or 0) > 0 and (new_after is None or new_after < (old_cnt or 0)):
                report.ok = False
                report.mismatches.append(f"{schema.name}: old={old_cnt}, new={new_after}")

            report.tables.append(
                TableTransferResult(
                    table=schema.name,
                    status="transferred",
                    old_count=old_cnt,
                    new_count_before=new_before,
                    new_count_after=new_after,
                    rows_upserted=upserted,
                )
            )

        if confirm_write and report.ok and not report.mismatches:
            await self.write_completion_marker(report)
            report.message = "Live data transfer completed and verified with 0 mismatches."
        elif not confirm_write:
            report.message = "Dry-run completed (NO writes performed). Set TRANSFER_CONFIRM=yes to execute live transfer."
        else:
            report.message = f"Live transfer completed with issues/mismatches ({len(report.mismatches)})."

        return report


def load_transfer_config_from_env() -> dict[str, Any]:
    """Read transfer settings strictly from ENV (never hardcode secrets)."""
    old_url = (os.environ.get("OLD_SUPABASE_URL") or os.environ.get("SUPABASE_URL") or "").strip()
    old_key = (os.environ.get("OLD_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY") or "").strip()
    new_url = (os.environ.get("NEW_SUPABASE_URL") or "").strip()
    new_key = (os.environ.get("NEW_SUPABASE_KEY") or "").strip()
    new_db_url = (os.environ.get("NEW_DATABASE_URL") or "").strip()
    confirm_write = os.environ.get("TRANSFER_CONFIRM", "").strip().lower() == "yes"
    run_on_startup = os.environ.get("RUN_DATA_TRANSFER", "").strip().lower() in ("1", "true", "yes")
    return {
        "old_url": old_url,
        "old_key": old_key,
        "new_url": new_url,
        "new_key": new_key,
        "new_database_url": new_db_url,
        "confirm_write": confirm_write,
        "run_on_startup": run_on_startup,
    }


async def run_transfer_from_env(
    *,
    force_dry_run: bool = False,
    transport: HttpTransport | None = None,
) -> TransferReport:
    """
    Safe entrypoint used by both CLI and startup/owner-only trigger:
    - Always runs dry-run first and logs per-table counts.
    - Only writes when TRANSFER_CONFIRM=yes AND not force_dry_run.
    """
    cfg = load_transfer_config_from_env()
    missing = [
        name
        for name, val in (
            ("OLD_SUPABASE_URL/SUPABASE_URL", cfg["old_url"]),
            ("OLD_SUPABASE_KEY/SUPABASE_KEY", cfg["old_key"]),
            ("NEW_SUPABASE_URL", cfg["new_url"]),
            ("NEW_SUPABASE_KEY", cfg["new_key"]),
        )
        if not val
    ]
    if missing:
        rep = TransferReport(
            ok=False,
            mode="dry_run",
            message=f"Missing required environment variables: {', '.join(missing)}",
        )
        logger.warning("[DATA_TRANSFER] %s", rep.message)
        return rep

    if cfg["old_url"].rstrip("/") == cfg["new_url"].rstrip("/"):
        rep = TransferReport(
            ok=False,
            mode="dry_run",
            message="Safety block: OLD_SUPABASE_URL and NEW_SUPABASE_URL point to the same project.",
        )
        logger.error("[DATA_TRANSFER] %s", rep.message)
        return rep

    transfer = SupabaseDataTransfer(
        old_url=cfg["old_url"],
        old_key=cfg["old_key"],
        new_url=cfg["new_url"],
        new_key=cfg["new_key"],
        new_database_url=cfg["new_database_url"],
        transport=transport,
    )

    # Always run dry-run first and log counts
    dry_report = await transfer.run(confirm_write=False)
    logger.info(
        "[DATA_TRANSFER] DRY-RUN summary: tables=%d total_old_rows=%d auth=%s storage_buckets=%s",
        len(dry_report.tables),
        sum(t.old_count or 0 for t in dry_report.tables),
        dry_report.auth_report.get("users_detected", "n/a"),
        dry_report.storage_report.get("bucket_count", "n/a"),
    )
    if force_dry_run or not cfg["confirm_write"]:
        return dry_report

    live_report = await transfer.run(confirm_write=True, respect_completion_marker=True)
    logger.info(
        "[DATA_TRANSFER] LIVE summary: mode=%s ok=%s upserted=%d mismatches=%d",
        live_report.mode,
        live_report.ok,
        sum(t.rows_upserted for t in live_report.tables),
        len(live_report.mismatches),
    )
    return live_report


def format_report_text(report: TransferReport) -> str:
    lines = [
        f"=== NexaPilot Supabase Data Transfer ({report.mode.upper()}) ===",
        f"Status: {'OK' if report.ok else 'FAILED'} | {report.message}",
        f"{'TABLE':<28} {'STATUS':<24} {'OLD':>8} {'NEW_BEFORE':>10} {'NEW_AFTER':>10} {'UPSERTED':>8}",
        "-" * 94,
    ]
    for t in report.tables:
        lines.append(
            f"{t.table:<28} {t.status:<24} "
            f"{str(t.old_count if t.old_count is not None else '-'):>8} "
            f"{str(t.new_count_before if t.new_count_before is not None else '-'):>10} "
            f"{str(t.new_count_after if t.new_count_after is not None else '-'):>10} "
            f"{t.rows_upserted:>8}"
        )
        if t.error:
            lines.append(f"   ERROR: {redact_secrets(t.error)}")
    lines.append("-" * 94)
    lines.append(f"Auth (detect only): {json.dumps(report.auth_report, ensure_ascii=False)}")
    lines.append(f"Storage (detect only): {json.dumps(report.storage_report, ensure_ascii=False)}")
    if report.mismatches:
        lines.append(f"MISMATCHES: {', '.join(report.mismatches)}")
    return "\n".join(lines)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    report = asyncio.run(run_transfer_from_env())
    print(format_report_text(report))
    return 0 if report.ok and not report.mismatches else 1


if __name__ == "__main__":
    raise SystemExit(main())
