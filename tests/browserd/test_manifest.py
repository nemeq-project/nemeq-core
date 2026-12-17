"""G22-R2: контракт tool-манифеста и seed-навыка."""

from __future__ import annotations

import copy
import hashlib
import tomllib
from pathlib import Path

import pytest

from browserd.manifest import (
    CAPABILITY,
    ManifestError,
    QATUM_SCOPE,
    load_manifest,
    validate_manifest,
)

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "su" / "tools" / "browser_fetch" / "manifest.toml"
SKILL_DIR = ROOT / "zi" / "skills" / "web-sources"


def _manifest() -> dict:
    with MANIFEST.open("rb") as handle:
        return tomllib.load(handle)


def test_manifest_contract_for_browser_fetch():
    data = load_manifest(MANIFEST)
    assert data["name"] == "browser_fetch"
    assert data["capability"] == CAPABILITY == "web.browser.fetch"
    assert data["qatum_scope"] == QATUM_SCOPE == "web.browser.fetch"
    assert data["read_only"] is True and data["methods"] == ["GET"]
    assert data["endpoint"].startswith("unix://")
    assert data["endpoint_class"] == "subur.browser.worker"
    schema = data["args_schema"]
    assert schema["required"] == ["url"]
    assert schema["properties"]["url"]["type"] == "string"
    assert schema["properties"]["url"]["pattern"].startswith("^https://")
    assert data["egress"] == {
        "mode": "proxy", "proxy": "babu", "direct": False,
        "journal": "egress-ledger",
    }
    assert data["limits"]["max_bytes"] == 1024 * 1024


def test_manifest_unknown_field_rejected():
    data = _manifest()
    data["unsafe"] = True
    with pytest.raises(ManifestError) as ei:
        validate_manifest(data)
    assert "unknown fields" in str(ei.value)


@pytest.mark.parametrize("path,value", [
    (("name",), "web_fetch"),
    (("capability",), "web:fetch"),
    (("qatum_scope",), "web:fetch"),
    (("read_only",), False),
    (("methods",), ["GET", "POST"]),
    (("read_only",), "true"),
])
def test_manifest_security_fields_rejected(path, value):
    data = _manifest()
    data[path[0]] = value
    with pytest.raises(ManifestError):
        validate_manifest(data)


def test_manifest_nested_contract_rejected():
    data = _manifest()
    data["egress"]["direct"] = True
    with pytest.raises(ManifestError):
        validate_manifest(data)
    data = _manifest()
    data["args_schema"]["additionalProperties"] = True
    with pytest.raises(ManifestError):
        validate_manifest(data)
    data = _manifest()
    data["limits"]["max_bytes"] = 0
    with pytest.raises(ManifestError):
        validate_manifest(data)
    data = _manifest()
    data["args_schema"]["properties"]["url"]["pattern"] = ".*"
    with pytest.raises(ManifestError):
        validate_manifest(data)


def test_manifest_loader_rejects_missing_and_bad_toml(tmp_path):
    with pytest.raises(ManifestError):
        load_manifest(tmp_path / "absent.toml")
    bad = tmp_path / "bad.toml"
    bad.write_text("name = [broken\n", encoding="utf-8")
    with pytest.raises(ManifestError):
        load_manifest(bad)


def test_validate_manifest_does_not_mutate_input():
    data = copy.deepcopy(_manifest())
    before = copy.deepcopy(data)
    validate_manifest(data)
    assert data == before


def test_skill_seed_matches_r1_model_and_tool_catalog():
    from apiserver.skills import SkillError, validate_skill_registry

    with (SKILL_DIR / "skill.toml").open("rb") as handle:
        skill = tomllib.load(handle)
    body = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    expected = "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
    assert skill["name"] == "web-sources"
    assert skill["version"] == "1.0.0"
    assert skill["digest"] == expected
    assert skill["instructions"].strip() == body.strip()
    assert skill["knowledge"] == []
    assert [tool["name"] for tool in skill["tools"]] == ["web_fetch", "browser_fetch"]
    assert "browser_fetch" in body and "captcha_required" in body

    manifest = load_manifest(MANIFEST)
    catalog = {"web_fetch": "web:fetch", manifest["name"]: manifest["capability"]}
    accepted = validate_skill_registry([skill], catalog)
    assert accepted[0]["name"] == "web-sources"

    # Без каталога с browser_fetch навык отклоняется (R1 fail-closed).
    with pytest.raises(SkillError):
        validate_skill_registry([skill], {"web_fetch": "web:fetch"})
