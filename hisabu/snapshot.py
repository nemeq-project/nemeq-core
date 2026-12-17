"""Shared Hisabu policy snapshot file (G19 #371c).

A single writer (apiserver/bootstrap) publishes one snapshot for every
Hisabu client (Idu, llm-gateway). Clients open Hisabu read-only for policies
and never call set_policies, so their policy_version cannot overwrite each
other.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .errors import InvalidConfig
from .model import Policies, Quota, Scope


def _quota_dict(q: Quota) -> dict[str, Any]:
    return {
        "max_tokens_per_day": q.max_tokens_per_day,
        "max_requests_per_day": q.max_requests_per_day,
        "max_tokens_per_call": q.max_tokens_per_call,
    }


def write_policy_snapshot(path: str | Path, policies: Policies, version: str) -> None:
    if not isinstance(policies, Policies):
        raise InvalidConfig("policies must be Policies")
    if not isinstance(version, str) or not version or len(version) > 256:
        raise InvalidConfig("version must be a non-empty str")
    rows = [
        {"kind": scope.kind, "id": scope.id, **_quota_dict(quota)}
        for scope, quota in sorted(policies.items(), key=lambda item: (item[0].kind, item[0].id))
    ]
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": version, "policies": rows}, fh, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read_policy_snapshot(path: str | Path) -> tuple[Policies, str]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InvalidConfig(f"policy snapshot unreadable: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("policies"), list):
        raise InvalidConfig("policy snapshot shape")
    version = data.get("version")
    if not isinstance(version, str):
        raise InvalidConfig("policy snapshot version")
    quotas: dict[Scope, Quota] = {}
    for row in data["policies"]:
        if not isinstance(row, dict):
            raise InvalidConfig("policy snapshot row")
        scope = Scope(str(row.get("kind", "")), row.get("id"))
        quotas[scope] = Quota(
            max_tokens_per_day=row.get("max_tokens_per_day"),
            max_requests_per_day=row.get("max_requests_per_day"),
            max_tokens_per_call=row.get("max_tokens_per_call"),
        )
    return Policies(quotas), version
