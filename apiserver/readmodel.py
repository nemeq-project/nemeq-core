"""Admin read-model: apiserver quota policies + Hisabu usage.

G19-R4 (#372). Read-only summary for a global admin. Hisabu is an in-process
module and stores usage in ``hisabu.sqlite`` (``docs/architecture/HISABU_ADR.md``
§3.2); this read-model opens that database read-only and never writes anything.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .rbac import grant_allows

ACTIVE_RESERVATION_STATES: tuple[str, ...] = ("reserved", "sent", "unknown")
_SCOPE_KINDS: tuple[str, ...] = ("installation", "subsystem", "agent", "incarnation")
_LEDGER_REQUIRED: frozenset[str] = frozenset({
    "ts", "scope_chain", "tokens_prompt", "tokens_completion", "tokens_reasoning",
    "tokens_cached", "total_tokens", "requests", "cost", "currency",
})
_RESERVATION_REQUIRED: frozenset[str] = frozenset({
    "scope_chain", "state", "estimated_tokens", "expires_at",
})


def _iso_utc(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _utc_day_start(now: float) -> float:
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _as_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    if result != result or result in (float("inf"), float("-inf")):
        return 0.0
    return result


def _empty_totals() -> dict[str, Any]:
    return {
        "requests": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "cached_tokens": 0,
        "total_tokens": 0,
        "cost": 0.0,
        "currencies": [],
        "invalid_scope_rows": 0,
        "_costs": {},
    }


def _empty_reservations() -> dict[str, Any]:
    return {
        "active": {"requests": 0, "tokens": 0},
        "by_state": {},
        "stale_reserved": {"requests": 0, "tokens": 0},
        "items": [],
    }


def _unavailable_usage(reason: str, detail: str | None,
                       since: float, until: float) -> dict[str, Any]:
    return {
        "source": "hisabu",
        "available": False,
        "reason": reason,
        "detail": detail,
        "window": {"since": since, "until": until},
        "totals": _empty_totals(),
        "items": [],
        "reservations": _empty_reservations(),
    }


def _decode_scope_chain(raw: Any) -> tuple[list[dict[str, str]] | None, str]:
    text = raw if isinstance(raw, str) else ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None, text
    if not isinstance(data, list) or not data:
        return None, text
    out: list[dict[str, str]] = []
    last_index = -1
    for pair in data:
        if not isinstance(pair, list) or len(pair) != 2:
            return None, text
        kind, ident = pair
        if not isinstance(kind, str) or not isinstance(ident, str) or not ident:
            return None, text
        if kind not in _SCOPE_KINDS:
            return None, text
        index = _SCOPE_KINDS.index(kind)
        if index <= last_index:
            return None, text
        last_index = index
        out.append({"kind": kind, "id": ident})
    if out[0]["kind"] != "installation":
        return None, text
    return out, text


def _scope_fields(raw: Any) -> dict[str, Any]:
    decoded, text = _decode_scope_chain(raw)
    return {
        "scope_chain": decoded,
        "scope_chain_raw": text,
        "scope_valid": decoded is not None,
    }


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _read_usage_rows(conn: sqlite3.Connection, since: float,
                     until: float) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    totals = _empty_totals()
    groups: dict[str, dict[str, Any]] = {}
    rows = conn.execute(
        "SELECT scope_chain, tokens_prompt, tokens_completion, tokens_reasoning, "
        "tokens_cached, total_tokens, requests, cost, currency "
        "FROM ledger WHERE ts >= ? AND ts <= ?",
        (since, until),
    ).fetchall()
    for row in rows:
        raw = row[0]
        scope = _scope_fields(raw)
        key = scope["scope_chain_raw"]
        group = groups.get(key)
        if group is None:
            group = {
                **scope,
                "requests": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "reasoning_tokens": 0,
                "cached_tokens": 0,
                "total_tokens": 0,
                "cost": 0.0,
                "_currencies": set(),
                "_costs": {},
            }
            groups[key] = group
        request_count = 1 if row[6] is None else _as_int(row[6])
        prompt = _as_int(row[1])
        completion = _as_int(row[2])
        reasoning = _as_int(row[3])
        cached = _as_int(row[4])
        total_tokens = _as_int(row[5])
        cost = _as_float(row[7])
        currency = row[8] if isinstance(row[8], str) else ""
        for target in (group, totals):
            target["requests"] += request_count
            target["prompt_tokens"] += prompt
            target["completion_tokens"] += completion
            target["reasoning_tokens"] += reasoning
            target["cached_tokens"] += cached
            target["total_tokens"] += total_tokens
            target["cost"] += cost
            target["_costs"][currency] = target["_costs"].get(currency, 0.0) + cost
        if currency:
            group["_currencies"].add(currency)
            totals.setdefault("_currencies", set()).add(currency)
        if not scope["scope_valid"]:
            totals["invalid_scope_rows"] += 1
    items: list[dict[str, Any]] = []
    for group in groups.values():
        currencies = sorted(group.pop("_currencies"))
        costs = group.pop("_costs")
        group["cost"] = sum(costs.values()) if len(costs) <= 1 else None
        group["cost_by_currency"] = {
            (cur or "unknown"): round(value, 6) for cur, value in sorted(costs.items())
        }
        items.append({**group, "currencies": currencies})
    items.sort(key=lambda item: (-item["total_tokens"], item["scope_chain_raw"]))
    totals["currencies"] = sorted(totals.pop("_currencies", set()))
    total_costs = totals.pop("_costs", {})
    totals["cost"] = sum(total_costs.values()) if len(total_costs) <= 1 else None
    totals["cost_by_currency"] = {
        (cur or "unknown"): round(value, 6) for cur, value in sorted(total_costs.items())
    }
    return totals, items


def _read_reservations(conn: sqlite3.Connection,
                       now: float) -> dict[str, Any]:
    result = _empty_reservations()
    placeholders = ", ".join("?" for _ in ACTIVE_RESERVATION_STATES)
    rows = conn.execute(
        "SELECT scope_chain, state, estimated_tokens, expires_at "
        f"FROM reservations WHERE state IN ({placeholders})",
        ACTIVE_RESERVATION_STATES,
    ).fetchall()
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        raw, state, tokens, expires_at = row
        scope = _scope_fields(raw)
        key = (scope["scope_chain_raw"], str(state))
        item = groups.get(key)
        if item is None:
            item = {
                **scope,
                "state": str(state),
                "requests": 0,
                "tokens": 0,
                "stale_requests": 0,
                "stale_tokens": 0,
            }
            groups[key] = item
        tokens_int = _as_int(tokens)
        active = state in ("sent", "unknown") or (
            state == "reserved" and _as_float(expires_at) > now
        )
        stale = state == "reserved" and _as_float(expires_at) <= now
        if active:
            item["requests"] += 1
            item["tokens"] += tokens_int
            result["active"]["requests"] += 1
            result["active"]["tokens"] += tokens_int
            state_totals = result["by_state"].setdefault(
                str(state), {"requests": 0, "tokens": 0},
            )
            state_totals["requests"] += 1
            state_totals["tokens"] += tokens_int
        if stale:
            item["stale_requests"] += 1
            item["stale_tokens"] += tokens_int
            result["stale_reserved"]["requests"] += 1
            result["stale_reserved"]["tokens"] += tokens_int
    result["items"] = sorted(
        groups.values(),
        key=lambda item: (item["scope_chain_raw"], item["state"]),
    )
    return result


def read_hisabu_usage(db_path: str | Path | None, *, since: float,
                      until: float) -> dict[str, Any]:
    """Read Hisabu usage and active reservations without raising."""
    if db_path is None or str(db_path) == "":
        return _unavailable_usage("not_configured", None, since, until)
    path = Path(db_path)
    if not path.exists():
        return _unavailable_usage("absent", None, since, until)
    if not path.is_file():
        return _unavailable_usage("not_file", None, since, until)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        ledger_columns = _columns(conn, "ledger")
        reservation_columns = _columns(conn, "reservations")
        missing_ledger = sorted(_LEDGER_REQUIRED - ledger_columns)
        missing_reservations = sorted(_RESERVATION_REQUIRED - reservation_columns)
        if missing_ledger or missing_reservations:
            missing = [f"ledger.{name}" for name in missing_ledger]
            missing += [f"reservations.{name}" for name in missing_reservations]
            return _unavailable_usage("schema", ", ".join(missing), since, until)
        totals, items = _read_usage_rows(conn, since, until)
        reservations = _read_reservations(conn, until)
    except sqlite3.OperationalError as exc:
        return _unavailable_usage("unreadable", type(exc).__name__, since, until)
    except sqlite3.DatabaseError as exc:
        return _unavailable_usage("schema", type(exc).__name__, since, until)
    except OSError as exc:
        return _unavailable_usage("unreadable", type(exc).__name__, since, until)
    finally:
        if conn is not None:
            conn.close()
    return {
        "source": "hisabu",
        "available": True,
        "reason": None,
        "detail": None,
        "window": {"since": since, "until": until},
        "totals": totals,
        "items": items,
        "reservations": reservations,
    }


def is_global_admin(grants: Iterable[Mapping[str, Any]], actor: str) -> bool:
    """True only for a global ``admin`` grant (scope ``*``, verb ``get``)."""
    if not actor:
        return False
    for grant in grants:
        if not isinstance(grant, Mapping):
            continue
        spec = grant.get("spec")
        if not isinstance(spec, Mapping):
            continue
        if spec.get("subject") != actor or spec.get("role") != "admin":
            continue
        if grant_allows(dict(grant), "get", "*"):
            return True
    return False


_QUOTA_SPEC_FIELDS = ("scope", "tokens", "requests", "cost", "currency", "concurrency",
                      "context", "readOnly")
_QUOTA_STATUS_FIELDS = ("used", "limit", "remaining", "reserved", "state", "updatedAt",
                        "updated_at", "tokens", "cost", "requests", "window")
_SECRET_KEY_RE = re.compile(r"(secret|token|password|passwd|credential|api[_-]?key|private[_-]?key|qatum)", re.I)


def _safe_value(value: Any, depth: int = 0) -> Any:
    """Только безопасные JSON-значения без секретных ключей (вглубь до 4 уровней)."""
    if depth > 4:
        return None
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            # точный ключ "tokens" — легитимное число квоты; всё остальное
            # с подстрокой token (access_tokens, refresh_tokens) — отсекаем
            if not isinstance(key, str) or (key != "tokens" and _SECRET_KEY_RE.search(key)):
                continue
            out[key] = _safe_value(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_safe_value(item, depth + 1) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return None


def _quota_view(obj: Mapping[str, Any]) -> dict[str, Any]:
    """Публичная проекция Quota по allowlist полей (неизвестные/секретные не выводятся)."""
    spec = obj.get("spec")
    status = obj.get("status")
    spec_src = spec if isinstance(spec, Mapping) else {}
    status_src = status if isinstance(status, Mapping) else {}
    spec_dict = {k: _safe_value(spec_src[k]) for k in _QUOTA_SPEC_FIELDS if k in spec_src}
    status_dict = {k: _safe_value(status_src[k]) for k in _QUOTA_STATUS_FIELDS if k in status_src}
    return {
        "name": str(obj.get("name") or ""),
        "scope": str(spec_src.get("scope") or ""),
        "spec": spec_dict,
        "status": status_dict,
    }


def build_admin_read_model(quota_objects: Iterable[Mapping[str, Any]],
                           *, hisabu_db: str | Path | None,
                           now: float) -> dict[str, Any]:
    """Build the read-only admin summary."""
    since = _utc_day_start(now)
    usage = read_hisabu_usage(hisabu_db, since=since, until=now)
    quotas = [
        _quota_view(obj) for obj in quota_objects if isinstance(obj, Mapping)
    ]
    quotas.sort(key=lambda item: item["name"])
    totals = usage["totals"]
    reservations = usage["reservations"]
    return {
        "apiVersion": "nemeq.io/v1alpha1",
        "kind": "AdminReadModel",
        "readOnly": True,
        "generatedAt": _iso_utc(now),
        "window": {
            "since": since,
            "until": now,
            "sinceUTC": _iso_utc(since),
            "untilUTC": _iso_utc(now),
        },
        "quotas": {
            "source": "apiserver",
            "total": len(quotas),
            "items": quotas,
        },
        "usage": usage,
        "totals": {
            "quotas": len(quotas),
            "requests": totals["requests"],
            "total_tokens": totals["total_tokens"],
            "cost": totals["cost"],
            "reserved_requests": reservations["active"]["requests"],
            "reserved_tokens": reservations["active"]["tokens"],
        },
    }
