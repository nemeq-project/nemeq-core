"""Тесты прав: агент не может выдать право сам, отзыв действует сразу."""

from __future__ import annotations

import json

from idu.authz import CapdFileAuthorizer, StaticAuthorizer


def test_static_allows_only_listed(tmp_path):
    auth = StaticAuthorizer({"vera": {"llm.call"}})
    assert auth.check("vera")
    assert not auth.check("other")


def test_capd_file_reads_grants(tmp_path):
    path = tmp_path / "capd_state.json"
    path.write_text(json.dumps({"grants": {"vera": ["llm.call"]}}), encoding="utf-8")
    auth = CapdFileAuthorizer(path)
    assert auth.check("vera")
    assert not auth.check("vera", "llm.call:polza")
    assert not auth.check("other")


def test_capd_revoke_takes_effect_without_restart(tmp_path):
    path = tmp_path / "capd_state.json"
    path.write_text(json.dumps({"grants": {"vera": ["llm.call"]}}), encoding="utf-8")
    auth = CapdFileAuthorizer(path)
    assert auth.check("vera")
    path.write_text(json.dumps({"grants": {}}), encoding="utf-8")
    assert not auth.check("vera")


def test_capd_missing_or_broken_file_denies(tmp_path):
    auth = CapdFileAuthorizer(tmp_path / "absent.json")
    assert not auth.check("vera")
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert not CapdFileAuthorizer(broken).check("vera")


def test_provider_scoped_capability(tmp_path):
    path = tmp_path / "capd_state.json"
    path.write_text(
        json.dumps({"grants": {"vera": ["llm.call:polza"]}}), encoding="utf-8"
    )
    auth = CapdFileAuthorizer(path)
    assert auth.check("vera", "llm.call:polza")
    assert not auth.check("vera", "llm.call")
