"""G22-R1 (#389): admission навыков — tools[] существуют, qatum совпадает."""

from __future__ import annotations

import pytest

from apiserver.admission import admit
from apiserver.resources import Reject, validate_spec
from apiserver._testkit import API, call, server  # noqa: F401

ADMIN = {"name": "admin", "spec": {"subject": "root", "role": "admin",
                                   "scope": "*", "verbs": ["*"]}}
DIGEST = "sha256:" + "a" * 64
CATALOG = {"web_fetch": "web:fetch", "browser_fetch": "web.browser.fetch"}


def skill(name: str = "web-sources", **overrides) -> dict:
    entry = {
        "name": name,
        "version": "1.0.0",
        "digest": DIGEST,
        "instructions": "Use web_fetch for static pages, browser_fetch for JS.",
        "tools": [{"name": "web_fetch", "qatum": "web:fetch"}],
        "knowledge": ["knowledge/web-sources.md"],
    }
    entry.update(overrides)
    return entry


def zi(name: str = "skill-zi", entries: list | None = None) -> dict:
    return {
        "name": name,
        "spec": {
            "image": "zi-image",
            "digest": DIGEST,
            "manifest": {"skills": [skill()] if entries is None else entries},
        },
    }


def su(name: str = "tools-su", tools: object = None) -> dict:
    return {
        "name": name,
        "spec": {
            "image": "su-image",
            "digest": DIGEST,
            "manifest": {} if tools is None else {"tools": tools},
        },
    }


def test_admit_zi_skill_with_existing_tool_allows() -> None:
    decision = admit("Zi", zi(), verb="create", grants=[ADMIN], quotas=[],
                     actor="root", tools=CATALOG)
    assert decision.allowed is True
    assert decision.status == 200
    assert decision.spec["manifest"]["skills"][0]["name"] == "web-sources"


def test_admit_zi_missing_tool_denies() -> None:
    entries = [skill(tools=[{"name": "missing_tool", "qatum": "web:fetch"}])]
    decision = admit("Zi", zi(entries=entries), verb="create", grants=[ADMIN],
                     quotas=[], actor="root", tools=CATALOG)
    assert decision.allowed is False
    assert decision.status == 422
    assert decision.audit is not None
    assert decision.audit["result"] == "deny"
    assert "missing_tool" in decision.detail
    assert "not registered" in decision.detail


def test_admit_zi_qatum_mismatch_denies() -> None:
    entries = [skill(tools=[{"name": "web_fetch", "qatum": "web:fetch.other"}])]
    decision = admit("Zi", zi(entries=entries), verb="create", grants=[ADMIN],
                     quotas=[], actor="root", tools=CATALOG)
    assert decision.allowed is False
    assert decision.status == 422
    assert "web:fetch.other" in decision.detail
    assert "!=" in decision.detail


def test_admit_zi_skill_runtime_denies() -> None:
    entry = skill()
    entry["runtime"] = {"loop": True}
    decision = admit("Zi", zi(entries=[entry]), verb="create", grants=[ADMIN],
                     quotas=[], actor="root", tools=CATALOG)
    assert decision.allowed is False
    assert decision.status == 422
    assert "instruction-only" in decision.detail


def test_admit_zi_skills_require_a_tool_registry() -> None:
    decision = admit("Zi", zi(), verb="create", grants=[ADMIN], quotas=[],
                     actor="root")
    assert decision.allowed is False
    assert decision.status == 422
    assert "tool registry" in decision.detail


def test_admit_zi_without_skills_is_not_affected() -> None:
    body = {"name": "plain-zi", "spec": {"image": "zi-image", "digest": DIGEST}}
    decision = admit("Zi", body, verb="create", grants=[ADMIN], quotas=[],
                     actor="root")
    assert decision.allowed is True


def test_admit_zi_empty_skill_registry_allows_without_catalog() -> None:
    decision = admit("Zi", zi(entries=[]), verb="create", grants=[ADMIN],
                     quotas=[], actor="root")
    assert decision.allowed is True


def test_admit_zi_skill_registry_must_be_a_list() -> None:
    body = zi()
    body["spec"]["manifest"]["skills"] = {"web-sources": skill()}
    decision = admit("Zi", body, verb="create", grants=[ADMIN], quotas=[],
                     actor="root")
    assert decision.allowed is False
    assert decision.status == 422
    assert "must be a list" in decision.detail


def test_admit_zi_manifest_must_be_an_object() -> None:
    body = {"name": "bad-zi", "spec": {"image": "zi-image", "digest": DIGEST,
                                       "manifest": []}}
    with pytest.raises(Reject):
        validate_spec("Zi", body["spec"])
    decision = admit("Zi", body, verb="create", grants=[ADMIN], quotas=[],
                     actor="root")
    assert decision.allowed is False
    assert decision.status == 422


def test_admit_su_tool_registry_is_validated() -> None:
    decision = admit("Su", su(), verb="create", grants=[ADMIN], quotas=[],
                     actor="root")
    assert decision.allowed is True

    ok = su(tools=[{"name": "web_fetch", "qatum": "web:fetch"}])
    assert admit("Su", ok, verb="create", grants=[ADMIN], quotas=[],
                 actor="root").allowed is True

    bad = su(tools=[{"name": "web_fetch"}])
    decision = admit("Su", bad, verb="create", grants=[ADMIN], quotas=[],
                     actor="root")
    assert decision.allowed is False
    assert decision.status == 422


def test_api_zi_skills_use_su_tool_registry(server) -> None:
    status, created = call(server, "POST", f"{API}/sus",
                           body=su(tools=[{"name": "web_fetch", "qatum": "web:fetch"}]))
    assert status == 201
    assert created["spec"]["manifest"]["tools"][0]["name"] == "web_fetch"

    status, created = call(server, "POST", f"{API}/zis", body=zi())
    assert status == 201
    assert created["spec"]["manifest"]["skills"][0]["name"] == "web-sources"


def test_api_zi_skill_without_su_tool_is_denied(server) -> None:
    status, err = call(server, "POST", f"{API}/zis", body=zi())
    assert status == 422
    assert err["reason"] == "Invalid"
    assert "not registered" in err["detail"]


def test_api_zi_skill_qatum_mismatch_is_denied(server) -> None:
    call(server, "POST", f"{API}/sus",
         body=su(tools=[{"name": "web_fetch", "qatum": "web:fetch"}]))
    entries = [skill(tools=[{"name": "web_fetch", "qatum": "web:other"}])]
    status, err = call(server, "POST", f"{API}/zis", body=zi(entries=entries))
    assert status == 422
    assert "!=" in err["detail"]


def test_api_su_malformed_tool_registry_is_denied(server) -> None:
    status, err = call(server, "POST", f"{API}/sus", body=su(tools=[{"name": "x"}]))
    assert status == 422
    assert err["reason"] == "Invalid"
