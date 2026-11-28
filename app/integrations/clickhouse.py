"""Case store + reminder queue. Live: ClickHouse (HTTP interface, tables `cases`, `reminders`).
Stub: in-memory dict (lost on restart). Owner: lane:core.
Sensitive fields are stored only here, never in logs and never sent to Gemini.

Live layout: one row per case version in `cases` (ReplacingMergeTree by updated_at, read with
FINAL), the whole case as a JSON string in `data`. Reminders are also written to `reminders`
so the worker can query due ones. Any ClickHouse failure raises IntegrationError (HTTP 502):
we never silently mix live and in-memory storage, because a case would then vanish mid-demo."""

import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import TIMEOUT_S, IntegrationError, env, key_mode, require

IMPLEMENTED = True
_lock = threading.Lock()
_cases: dict[str, dict[str, Any]] = {}

_schema_ready = False
_schema_lock = threading.Lock()
# Read-your-writes on ClickHouse Cloud (several replicas behind one endpoint).
_READ_SETTINGS = {"select_sequential_consistency": "1"}

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS cases (
        case_id String,
        verify_request String,
        data String,
        updated_at DateTime64(3, 'UTC')
    ) ENGINE = ReplacingMergeTree(updated_at) ORDER BY case_id""",
    """CREATE TABLE IF NOT EXISTS reminders (
        case_id String,
        send_at DateTime64(3, 'UTC'),
        text String,
        status String,
        updated_at DateTime64(3, 'UTC')
    ) ENGINE = ReplacingMergeTree(updated_at) ORDER BY (case_id, send_at)""",
]


def mode() -> str:
    return key_mode(IMPLEMENTED, "CLICKHOUSE_HOST", "CLICKHOUSE_USER", "CLICKHOUSE_PASSWORD")


def _live() -> bool:
    host = require("CLICKHOUSE_HOST", "ClickHouse", IMPLEMENTED)
    return IMPLEMENTED and bool(host)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _ch_dt(iso_str: str) -> str:
    """ISO 8601 (any offset) -> 'YYYY-MM-DD HH:MM:SS.fff' in UTC, as DateTime64 expects."""
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _post(sql: str, body: str | None = None, params: dict[str, str] | None = None,
          client: httpx.Client | None = None) -> str:
    """Run one statement over the HTTP interface. Errors never include row data (may be sensitive)."""
    host = env("CLICKHOUSE_HOST") or ""
    headers = {"X-ClickHouse-User": env("CLICKHOUSE_USER") or "default",
               "X-ClickHouse-Key": env("CLICKHOUSE_PASSWORD") or ""}
    query = {"query": sql, **(params or {})}
    try:
        if client is None:
            with httpx.Client(timeout=TIMEOUT_S) as c:
                r = c.post(host, params=query, headers=headers, content=body or "")
        else:
            r = client.post(host, params=query, headers=headers, content=body or "")
    except httpx.HTTPError as e:
        raise IntegrationError(f"ClickHouse unreachable: {type(e).__name__}") from e
    if r.status_code >= 400:
        code = r.headers.get("X-ClickHouse-Exception-Code", "?")
        raise IntegrationError(f"ClickHouse error HTTP {r.status_code} (code {code})")
    return r.text


def _ensure_schema(client: httpx.Client | None = None) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if not _schema_ready:
            for ddl in SCHEMA:
                _post(ddl, client=client)
            _schema_ready = True  # only after both tables exist


def _select_rows(sql: str, params: dict[str, str], client: httpx.Client | None = None) -> list[dict]:
    _ensure_schema(client)
    text = _post(sql, params={**params, **_READ_SETTINGS, "default_format": "JSONEachRow"},
                 client=client)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _write_case(case: dict[str, Any], client: httpx.Client | None = None) -> None:
    _ensure_schema(client)
    row = {"case_id": case["case_id"], "verify_request": case.get("verify_request") or "",
           "data": json.dumps(case, ensure_ascii=False), "updated_at": _ch_dt(case["updated_at"])}
    _post("INSERT INTO cases FORMAT JSONEachRow", body=json.dumps(row, ensure_ascii=False),
          client=client)


def _write_reminders(case_id: str, reminders: list[dict], updated_at: str,
                     client: httpx.Client | None = None) -> None:
    rows = [json.dumps({"case_id": case_id, "send_at": _ch_dt(r["send_at"]), "text": r["text"],
                        "status": r.get("status", "scheduled"), "updated_at": _ch_dt(updated_at)},
                       ensure_ascii=False) for r in reminders]
    if rows:
        _post("INSERT INTO reminders FORMAT JSONEachRow", body="\n".join(rows), client=client)


def create_case(data: dict[str, Any], client: httpx.Client | None = None) -> str:
    case_id = uuid.uuid4().hex[:12]
    case = {**data, "case_id": case_id, "form": {}, "secure": {}, "reminders": [], "history": [],
            "phone": None, "updated_at": _now()}
    if _live():
        _write_case(case, client)
        return case_id
    with _lock:
        _cases[case_id] = case
    return case_id


def get_case(case_id: str, client: httpx.Client | None = None) -> dict[str, Any] | None:
    if _live():
        rows = _select_rows("SELECT data FROM cases FINAL WHERE case_id = {cid:String} LIMIT 1",
                            {"param_cid": case_id}, client)
        return json.loads(rows[0]["data"]) if rows else None
    with _lock:
        case = _cases.get(case_id)
        return None if case is None else {**case}


def update_case(case_id: str, client: httpx.Client | None = None, **changes: Any) -> dict[str, Any]:
    append_history = changes.pop("append_history", None)
    if _live():
        case = get_case(case_id, client)
        if case is None:
            raise KeyError(case_id)
        if append_history:
            case.setdefault("history", []).extend(append_history)
        case.update(changes, updated_at=_now())
        _write_case(case, client)
        if "reminders" in changes:
            _write_reminders(case_id, changes["reminders"], case["updated_at"], client)
        return case
    with _lock:
        if case_id not in _cases:
            raise KeyError(case_id)
        if append_history:
            _cases[case_id].setdefault("history", []).extend(append_history)
        _cases[case_id].update(changes, updated_at=_now())
        return {**_cases[case_id]}


def find_by_verify_request(request_id: str, client: httpx.Client | None = None) -> str | None:
    if _live():
        rows = _select_rows(
            "SELECT case_id FROM cases FINAL WHERE verify_request = {rid:String} LIMIT 1",
            {"param_rid": request_id}, client)
        return rows[0]["case_id"] if rows else None
    with _lock:
        return next((cid for cid, c in _cases.items() if c.get("verify_request") == request_id), None)


def _parse_ts(value: str) -> datetime | None:
    """Parse an ISO timestamp; naive values are treated as UTC. None if unparseable."""
    try:
        ts = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def get_due_reminders(now_iso: str) -> list[dict[str, Any]]:
    """Scheduled reminders with send_at <= now, for cases that have a bound phone.
    Timestamps are compared as datetimes (send_at may carry any UTC offset, e.g. +01:00)."""
    if _live():
        raise NotImplementedError  # TODO(core): SELECT FROM reminders WHERE status = 'scheduled' AND send_at <= now()
    now = _parse_ts(now_iso)
    if now is None:
        raise ValueError("now_iso must be an ISO 8601 timestamp")
    due = []
    with _lock:
        for case in _cases.values():
            phone = case.get("phone")
            if not phone:
                continue
            for i, r in enumerate(case.get("reminders", [])):
                send_at = _parse_ts(r.get("send_at", ""))
                if r.get("status") == "scheduled" and send_at is not None and send_at <= now:
                    due.append({
                        "case_id": case["case_id"],
                        "phone": phone,
                        "text": r["text"],
                        "reminder_index": i
                    })
    return due


def update_reminder_status(case_id: str, reminder_index: int, status: str) -> None:
    if _live():
        raise NotImplementedError  # TODO(core): UPDATE reminders SET status = status
    with _lock:
        case = _cases.get(case_id)
        if case and 0 <= reminder_index < len(case.get("reminders", [])):
            case["reminders"][reminder_index]["status"] = status
            case["updated_at"] = _now()


def get_funnel_metrics(client: httpx.Client | None = None) -> dict[str, int]:
    if _live():
        sql = """
        SELECT
            count() as total_cases,
            countIf(JSONExtractRaw(data, 'form') != '{}') as forms_started,
            countIf(JSONExtractRaw(data, 'phone_verified') = 'true') as verified_users
        FROM cases FINAL
        """
        rows = _select_rows(sql, {}, client)
        if not rows:
            return {"total_cases": 0, "forms_started": 0, "verified_users": 0}
        row = rows[0]
        return {
            "total_cases": int(row["total_cases"]),
            "forms_started": int(row["forms_started"]),
            "verified_users": int(row["verified_users"]),
        }
    with _lock:
        total = len(_cases)
        forms = sum(1 for c in _cases.values() if c.get("form"))
        verified = sum(1 for c in _cases.values() if c.get("phone_verified"))
        return {"total_cases": total, "forms_started": forms, "verified_users": verified}
