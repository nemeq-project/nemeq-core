"""Импорт legacy JSONL-ledger Idu/harness в единый Hisabu ledger (G19-R2).

Формат старого ledger: одна JSON-строка на вызов, поля `ts`, `request_id`,
`agent`, `status`, `prompt_tokens`, `completion_tokens`, `reasoning_tokens`,
`cached_tokens`, `total_tokens`, `cost_rub` (и, для новых строк,
`egress_call_id`). Импорт идемпотентен:

- `legacy_ref = "<source>:<line_no>"` — повторный импорт той же строки no-op;
- `attempt_id = line_no`, поэтому разные попытки с общим `request_id`
  не сливаются;
- между ledger (Idu vs harness) строки дедуплицируются только по стабильному
  id попытки: `attempt_key` или `egress_call_id`. Без стабильного id обе
  строки импортируются и попадают в `overlaps_possible`;
- `prefer_new=True` (Idu) заменяет ранее импортированную строку другого
  источника с тем же стабильным id; строка обычного (не импортированного)
  ledger не удаляется.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .errors import DbBusy, InvalidConfig, InvalidUsage
from .model import MAX_INT, Scope, Usage, encode_scope_chain
from .store import Hisabu


@dataclass(frozen=True)
class ImportReport:
    source_id: str
    path: str
    lines: int = 0
    imported: int = 0
    duplicates: int = 0
    hop_copies: int = 0
    replaced: int = 0
    overlaps_possible: int = 0
    invalid: int = 0
    legacy_tokens: int = 0
    imported_tokens: int = 0
    ledger_total_tokens: int = 0
    legacy_requests: int = 0
    imported_requests: int = 0
    events: tuple[dict, ...] = ()


def _legacy_usage(entry: Mapping[str, Any]) -> Usage:
    def field(name: str) -> int:
        value = entry.get(name, 0)
        if value is None:
            return 0
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidUsage(f"legacy {name} must be int")
        if value < 0 or value > MAX_INT:
            raise InvalidUsage(f"legacy {name} in out of range")
        return value

    supplied_total = entry.get("total_tokens")
    if supplied_total is not None:
        if (
            isinstance(supplied_total, bool)
            or not isinstance(supplied_total, int)
            or supplied_total < 0
        ):
            raise InvalidUsage("legacy total_tokens must be non-negative int")
    present = any(
        name in entry
        for name in ("prompt_tokens", "completion_tokens", "reasoning_tokens")
    )
    if not present and supplied_total is not None:
        prompt = int(supplied_total)
        completion = reasoning = 0
    else:
        prompt = field("prompt_tokens")
        completion = field("completion_tokens")
        reasoning = field("reasoning_tokens")
    cached = field("cached_tokens")
    if supplied_total is not None and prompt + completion + reasoning != int(supplied_total):
        raise InvalidUsage(
            "legacy total_tokens differs from prompt+completion+reasoning"
        )
    cost_raw = entry.get("cost_rub", entry.get("cost", 0.0))
    if cost_raw is None:
        cost_raw = 0.0
    if isinstance(cost_raw, bool) or not isinstance(cost_raw, (int, float)):
        raise InvalidUsage("legacy cost must be a number")
    cost = float(cost_raw)
    if not math.isfinite(cost) or cost < 0:
        raise InvalidUsage("legacy cost must be finite and non-negative")
    currency = entry.get("currency")
    if not isinstance(currency, str):
        currency = ""
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        reasoning_tokens=reasoning,
        cached_tokens=cached,
        cost=cost,
        currency=currency,
    )


def _legacy_outcome(status: Any) -> str:
    value = str(status or "ok").lower()
    if value in ("ok", "success"):
        return "ok"
    if value == "cached":
        return "cached"
    if value in ("reconciled", "timeout_unknown"):
        return "reconciled"
    return "failed"


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        str(path), timeout=5.0, isolation_level=None, check_same_thread=False
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA synchronous = FULL")
    return connection


def import_legacy(
    store: Hisabu,
    path: str | Path,
    *,
    source_id: str | None = None,
    scope_chain_for: Callable[[str | None, Mapping[str, Any]], Iterable[Scope]],
    prefer_new: bool = False,
) -> ImportReport:
    """Импортировать старый JSONL-ledger в `store` (единый ledger)."""
    legacy_path = Path(path)
    if not legacy_path.is_file():
        raise InvalidConfig(f"legacy ledger not found: {legacy_path}")
    source = source_id or str(legacy_path)
    if not isinstance(source, str) or not source:
        raise InvalidConfig("source_id must be a non-empty string")
    if not callable(scope_chain_for):
        raise InvalidConfig("scope_chain_for must be callable")
    connection = _connect(store.path)
    lines = imported = duplicates = hop_copies = replaced = overlaps = invalid = 0
    legacy_tokens = imported_tokens = legacy_requests = imported_requests = 0
    events: list[dict] = []
    try:
        connection.execute("BEGIN IMMEDIATE")
        for line_no, raw in enumerate(
            legacy_path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            lines += 1
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except ValueError as exc:
                invalid += 1
                events.append({"line": line_no, "action": "invalid", "reason": str(exc)})
                continue
            if not isinstance(entry, dict):
                invalid += 1
                events.append({"line": line_no, "action": "invalid", "reason": "not object"})
                continue
            try:
                ts = float(entry["ts"])
            except (KeyError, TypeError, ValueError):
                invalid += 1
                events.append({"line": line_no, "action": "invalid", "reason": "bad ts"})
                continue
            if not math.isfinite(ts):
                invalid += 1
                events.append({"line": line_no, "action": "invalid", "reason": "bad ts"})
                continue
            try:
                usage = _legacy_usage(entry)
                chain = tuple(scope_chain_for(entry.get("agent"), entry))
                scope_chain = encode_scope_chain(chain)
            except (InvalidConfig, InvalidUsage) as exc:
                invalid += 1
                events.append({"line": line_no, "action": "invalid", "reason": str(exc)})
                continue
            call_id_value = entry.get("request_id")
            call_id = (
                call_id_value
                if isinstance(call_id_value, str) and call_id_value
                else f"legacy:{source}:{line_no}"
            )
            attempt_id = line_no
            attempt_key = f"{call_id}:{attempt_id}"
            egress_value = entry.get("egress_call_id")
            egress_call_id = (
                egress_value
                if isinstance(egress_value, str) and egress_value
                else None
            )
            legacy_ref = f"{source}:{line_no}"
            legacy_tokens += usage.total_tokens
            legacy_requests += 1
            duplicate = connection.execute(
                "SELECT seq FROM ledger WHERE legacy_ref = ?", (legacy_ref,)
            ).fetchone()
            if duplicate is not None:
                duplicates += 1
                events.append(
                    {
                        "line": line_no,
                        "action": "duplicate_skipped",
                        "reason": "legacy_ref",
                        "legacy_ref": legacy_ref,
                    }
                )
                continue
            existing = connection.execute(
                "SELECT seq, legacy_ref FROM ledger WHERE attempt_key = ? LIMIT 1",
                (attempt_key,),
            ).fetchone()
            if existing is None and egress_call_id is not None:
                existing = connection.execute(
                    "SELECT seq, legacy_ref FROM ledger WHERE egress_call_id = ? LIMIT 1",
                    (egress_call_id,),
                ).fetchone()
            if existing is not None:
                if (
                    prefer_new
                    and existing["legacy_ref"] is not None
                    and existing["legacy_ref"] != legacy_ref
                ):
                    connection.execute(
                        "DELETE FROM ledger WHERE seq = ?", (int(existing["seq"]),)
                    )
                    replaced += 1
                    events.append(
                        {
                            "line": line_no,
                            "action": "import_replaced",
                            "reason": "prefer_new",
                            "legacy_ref": legacy_ref,
                            "previous_legacy_ref": existing["legacy_ref"],
                        }
                    )
                else:
                    hop_copies += 1
                    events.append(
                        {
                            "line": line_no,
                            "action": "import_duplicate_skipped",
                            "reason": "hop_copy",
                            "legacy_ref": legacy_ref,
                            "attempt_key": attempt_key,
                            "egress_call_id": egress_call_id,
                        }
                    )
                    continue
            if egress_call_id is None:
                overlap = connection.execute(
                    "SELECT 1 FROM ledger WHERE call_id = ? AND attempt_key <> ? LIMIT 1",
                    (call_id, attempt_key),
                ).fetchone()
                if overlap is not None:
                    overlaps += 1
                    events.append(
                        {
                            "line": line_no,
                            "action": "legacy_overlap_possible",
                            "legacy_ref": legacy_ref,
                            "attempt_key": attempt_key,
                        }
                    )
            outcome = _legacy_outcome(entry.get("status", entry.get("outcome")))
            policy_version = entry.get("policy_version")
            if not isinstance(policy_version, str):
                policy_version = ""
            pricing_version = entry.get("pricing_version")
            if not isinstance(pricing_version, str):
                pricing_version = ""
            connection.execute(
                """
                INSERT INTO ledger(
                    ts, reservation_id, call_id, attempt_key, egress_call_id, legacy_ref,
                    scope_chain, tokens_prompt, tokens_completion, tokens_reasoning,
                    tokens_cached, total_tokens, requests, cost, currency,
                    pricing_version, policy_version, outcome
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    f"legacy:{legacy_ref}",
                    call_id,
                    attempt_key,
                    egress_call_id,
                    legacy_ref,
                    scope_chain,
                    usage.prompt_tokens,
                    usage.completion_tokens,
                    usage.reasoning_tokens,
                    usage.cached_tokens,
                    usage.total_tokens,
                    1,
                    usage.cost,
                    usage.currency or "RUB",
                    pricing_version,
                    policy_version,
                    outcome,
                ),
            )
            imported += 1
            imported_tokens += usage.total_tokens
            imported_requests += 1
        row = connection.execute(
            "SELECT COALESCE(SUM(total_tokens), 0) AS tokens FROM ledger"
        ).fetchone()
        total_tokens = int(row["tokens"])
        connection.execute("COMMIT")
    except sqlite3.OperationalError as exc:
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DbBusy(str(exc)) from exc
        raise
    except BaseException:
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        connection.close()
    return ImportReport(
        source_id=source,
        path=str(legacy_path),
        lines=lines,
        imported=imported,
        duplicates=duplicates,
        hop_copies=hop_copies,
        replaced=replaced,
        overlaps_possible=overlaps,
        invalid=invalid,
        legacy_tokens=legacy_tokens,
        imported_tokens=imported_tokens,
        ledger_total_tokens=total_tokens,
        legacy_requests=legacy_requests,
        imported_requests=imported_requests,
        events=tuple(events),
    )
