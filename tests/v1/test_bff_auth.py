"""D3: BFF token/TLS contract."""

from __future__ import annotations

import pytest

from apiserver.bff_auth import (
    AuthError, TokenStore, authenticate, bearer, redact, validate_kalam_url,
)


def _store():
    store = TokenStore()
    store.add("t-good", kalam_id="k1", actor="root")
    store.add("t-old", kalam_id="k1", actor="root", expires_at=100.0)
    return store


def _headers(token="t-good", actor="root"):
    return {"Authorization": f"Bearer {token}", "X-Nemeq-Actor": actor}


def test_valid_token_and_actor():
    rec = authenticate(_headers(), _store(), kalam_id="k1", actor="root", now=50.0)
    assert rec.actor == "root"
    assert bearer(_headers()) == "t-good"


@pytest.mark.parametrize("headers", [
    {"X-Nemeq-Actor": "root"},
    {"Authorization": "Basic x", "X-Nemeq-Actor": "root"},
    _headers("bad"),
])
def test_401_bad_token(headers):
    with pytest.raises(AuthError) as exc:
        authenticate(headers, _store(), kalam_id="k1", actor="root")
    assert exc.value.status == 401


def test_403_actor_mismatch_and_cross_kalam():
    with pytest.raises(AuthError) as exc:
        authenticate(_headers(actor="other"), _store(), kalam_id="k1", actor="other")
    assert exc.value.status == 403
    with pytest.raises(AuthError) as exc:
        authenticate(_headers(), _store(), kalam_id="k2", actor="root")
    assert exc.value.status == 403


def test_expired_and_revoked():
    with pytest.raises(AuthError) as exc:
        authenticate(_headers("t-old"), _store(), kalam_id="k1", actor="root", now=100.0)
    assert exc.value.status == 401
    store = _store(); store.revoke("t-good")
    with pytest.raises(AuthError) as exc:
        authenticate(_headers(), store, kalam_id="k1", actor="root")
    assert exc.value.status == 401


def test_tls_url_rules():
    assert validate_kalam_url("https://k1.example/api", {"k1.example"}) == "https://k1.example/api"
    for url in ("http://k1.example", "https://evil.example", "https://k1.example?token=x",
                "https://user:pass@k1.example"):
        with pytest.raises(AuthError) as exc:
            validate_kalam_url(url, {"k1.example"})
        assert exc.value.status == 403


def test_redact():
    assert "***" in redact("Authorization: Bearer abc token=secret")
    assert "abc" not in redact("Bearer abc")
    assert "secret" not in redact("token=secret")
