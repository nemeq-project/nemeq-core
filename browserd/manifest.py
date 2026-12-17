"""Загрузка и строгая валидация manifest.toml инструмента browser_fetch.

Манифест — контракт tool-слоя (ADR G22-D1 §3): capability
``web.browser.fetch`` (отдельная от ``web_fetch``), endpoint воркера,
args_schema, limits, egress-политика. Неизвестные поля запрещены, чтобы
опечатка не отключила проверку.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

CAPABILITY = "web.browser.fetch"
QATUM_SCOPE = "web.browser.fetch"
NAME = "browser_fetch"

_TOP_LEVEL = {
    "schema_version", "name", "capability", "qatum_scope", "endpoint",
    "endpoint_class", "read_only", "methods", "args_schema", "limits", "egress",
    "description",
}
_LIMIT_KEYS = {"max_bytes", "timeout_s", "max_zip_members",
               "max_zip_uncompressed_bytes"}
_EGRESS_KEYS = {"mode", "proxy", "direct", "journal"}


class ManifestError(ValueError):
    """Манифест инструмента не соответствует контракту."""


def _positive_int(value: object, name: str, *, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ManifestError(f"{name} must be a positive int")
    if maximum is not None and value > maximum:
        raise ManifestError(f"{name} exceeds maximum {maximum}")
    return value


def validate_manifest(data: object) -> dict:
    if not isinstance(data, dict):
        raise ManifestError("manifest must be an object")
    unknown = set(data) - _TOP_LEVEL
    if unknown:
        raise ManifestError(f"unknown fields: {sorted(unknown)}")
    if data.get("schema_version") != 1:
        raise ManifestError("schema_version must be 1")
    if data.get("name") != NAME:
        raise ManifestError(f"name must be {NAME!r}")
    if data.get("capability") != CAPABILITY:
        raise ManifestError(f"capability must be {CAPABILITY!r}")
    if data.get("qatum_scope") != QATUM_SCOPE:
        raise ManifestError(f"qatum_scope must be {QATUM_SCOPE!r}")
    for key in ("endpoint", "endpoint_class"):
        value = data.get(key)
        if not isinstance(value, str) or not value:
            raise ManifestError(f"{key} must be a non-empty string")
    if data.get("read_only") is not True:
        raise ManifestError("read_only must be true")
    if data.get("methods") != ["GET"]:
        raise ManifestError("methods must be ['GET']")

    schema = data.get("args_schema")
    if not isinstance(schema, dict):
        raise ManifestError("args_schema must be an object")
    if schema.get("type") != "object":
        raise ManifestError("args_schema.type must be 'object'")
    if schema.get("additionalProperties") is not False:
        raise ManifestError("args_schema.additionalProperties must be false")
    required = schema.get("required")
    if not isinstance(required, list) or "url" not in required:
        raise ManifestError("args_schema.required must contain 'url'")
    props = schema.get("properties")
    if not isinstance(props, dict) or "url" not in props:
        raise ManifestError("args_schema.properties.url is required")
    url_prop = props["url"]
    if not isinstance(url_prop, dict) or url_prop.get("type") != "string":
        raise ManifestError("url property must be a string")
    if not str(url_prop.get("pattern", "")).startswith("^https://"):
        raise ManifestError("url pattern must require https://")

    limits = data.get("limits")
    if not isinstance(limits, dict):
        raise ManifestError("limits must be an object")
    if set(limits) != _LIMIT_KEYS:
        raise ManifestError(f"limits keys must be {sorted(_LIMIT_KEYS)}")
    _positive_int(limits["max_bytes"], "limits.max_bytes", maximum=16 * 1024 * 1024)
    timeout = limits["timeout_s"]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ManifestError("limits.timeout_s must be positive")
    _positive_int(limits["max_zip_members"], "limits.max_zip_members", maximum=1024)
    _positive_int(limits["max_zip_uncompressed_bytes"],
                  "limits.max_zip_uncompressed_bytes", maximum=64 * 1024 * 1024)

    egress = data.get("egress")
    if not isinstance(egress, dict):
        raise ManifestError("egress must be an object")
    if set(egress) != _EGRESS_KEYS:
        raise ManifestError(f"egress keys must be {sorted(_EGRESS_KEYS)}")
    if egress.get("mode") != "proxy":
        raise ManifestError("egress.mode must be 'proxy'")
    if egress.get("proxy") != "babu":
        raise ManifestError("egress.proxy must be 'babu'")
    if egress.get("direct") is not False:
        raise ManifestError("egress.direct must be false")
    if egress.get("journal") != "egress-ledger":
        raise ManifestError("egress.journal must be 'egress-ledger'")
    return data


def load_manifest(path: str | Path) -> dict:
    manifest_path = Path(path)
    try:
        with manifest_path.open("rb") as handle:
            data = tomllib.load(handle)
    except OSError as exc:
        raise ManifestError(f"cannot read manifest: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(f"invalid TOML: {exc}") from exc
    return validate_manifest(data)
