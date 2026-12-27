"""G19-R4 (#372): apiserver с NEMEQ_BFF_TOKENS реально стартует (импорт TokenStore).

Живой прогон на стенде выявил: в main `apiserver/__main__.py` использовал
TokenStore.from_file, но не импортировал его → NameError при старте с
NEMEQ_BFF_TOKENS (apiserver падал в restarts-цикле).
"""
from __future__ import annotations

import hashlib
import json

import pytest

from apiserver import __main__ as apisrv_main


class _FakeStore:
    def __init__(self, path):
        self.path = path
        self.closed = False

    def close(self):
        self.closed = True


def _tokens(tmp_path, monkeypatch):
    tok = "tok-admin-test-0123456789"
    path = tmp_path / "bff_tokens.json"
    path.write_text(json.dumps([{
        "token_hash": hashlib.sha256(tok.encode()).hexdigest(),
        "kalam_id": "nemeq-dev", "actor": "root", "expires_at": 0.0, "revoked": False,
    }]), encoding="utf-8")
    monkeypatch.setenv("NEMEQ_BFF_TOKENS", str(path))
    monkeypatch.setenv("NEMEQ_BFF_KALAM_ID", "nemeq-dev")
    monkeypatch.setenv("NEMEQ_LEASE_KEY", "lease-key-0123456789abcdef")
    monkeypatch.setenv("NEMEQ_HISABU_DB", str(tmp_path / "hisabu.sqlite"))
    monkeypatch.delenv("NEMEQ_BFF_TOKEN", raising=False)
    return path


def test_apiserver_main_builds_bff_auth_from_tokens(tmp_path, monkeypatch):
    _tokens(tmp_path, monkeypatch)
    seen = {}

    monkeypatch.setattr(apisrv_main, "resolve_store", lambda args: tmp_path / "store")
    monkeypatch.setattr(apisrv_main, "Store", _FakeStore)
    monkeypatch.setattr("massaru.staging.resolve_staging_root", lambda: tmp_path / "staging")
    monkeypatch.setattr("apiserver.bootstrap.ensure_bootstrap_grants", lambda store: None)
    monkeypatch.setattr(apisrv_main, "Api", lambda *a, **kw: {"api": True, **kw})
    monkeypatch.setattr(apisrv_main, "identity_snapshot", lambda: ({"id": "x"}, {}))
    monkeypatch.setattr(apisrv_main, "build_openapi", lambda: {"openapi": "3"})
    monkeypatch.setattr(apisrv_main, "serve", lambda *a, **kw: seen.update(kw) or {})

    assert apisrv_main.main([str(tmp_path / "store")]) == 0
    assert seen.get("bff_auth") is not None
    rec = seen["bff_auth"].authenticate("tok-admin-test-0123456789",
                                        kalam_id="nemeq-dev", actor="root")
    assert rec.actor == "root" and rec.kalam_id == "nemeq-dev"
    assert seen["bff_kalam_id"] == "nemeq-dev"
    assert seen.get("bff_auth") is not None


def test_apiserver_main_requires_kalam_id_with_tokens(tmp_path, monkeypatch):
    _tokens(tmp_path, monkeypatch)
    monkeypatch.delenv("NEMEQ_BFF_KALAM_ID", raising=False)
    monkeypatch.setattr(apisrv_main, "resolve_store", lambda args: tmp_path / "store")
    monkeypatch.setattr(apisrv_main, "Store", _FakeStore)
    monkeypatch.setattr("massaru.staging.resolve_staging_root", lambda: tmp_path / "staging")
    monkeypatch.setattr("apiserver.bootstrap.ensure_bootstrap_grants", lambda store: None)
    with pytest.raises(SystemExit, match="NEMEQ_BFF_KALAM_ID"):
        apisrv_main.main([str(tmp_path / "store")])
