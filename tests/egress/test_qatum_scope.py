"""G22-R2: отдельный qatum scope web.browser.fetch."""

from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from egress.issuer import IssuerError, QatumIssuer
from egress.qatum import (
    BROWSER_SCOPE,
    JtiRegistry,
    QatumError,
    QatumVerifier,
    issue_qatum,
)

AUD = "browserd"
EP = "ep-1"
ORIGIN = "https://example.com"
PATH = "/page"


def _verifier(tmp_path, key, scope="web:fetch"):
    return QatumVerifier(
        key.public_key(), audience=AUD, current_epoch=lambda ep: 3,
        registry=JtiRegistry(tmp_path / "jti.json"), scope=scope,
        clock=lambda: 1000.0,
    )


def _token(key, *, scope=BROWSER_SCOPE, jti="j1"):
    return issue_qatum(
        key, epishu_id=EP, incarnation_epoch=3, aud=AUD, exp=1060.0,
        jti=jti, method="GET", origin=ORIGIN, path=PATH, now=1000.0,
        scope=scope,
    )


def test_browser_scope_verified_only_by_browser_scope_verifier(tmp_path):
    key = Ed25519PrivateKey.generate()
    token = _token(key)
    claims = _verifier(tmp_path, key, scope=BROWSER_SCOPE).verify(
        token, epishu_id=EP, method="GET", origin=ORIGIN, path=PATH,
    )
    assert claims.scope == BROWSER_SCOPE
    with pytest.raises(QatumError, match="bad_scope"):
        _verifier(tmp_path, key).verify(
            token, epishu_id=EP, method="GET", origin=ORIGIN, path=PATH,
        )


def test_web_fetch_scope_rejected_by_browser_verifier(tmp_path):
    key = Ed25519PrivateKey.generate()
    token = _token(key, scope="web:fetch", jti="j2")
    with pytest.raises(QatumError, match="bad_scope"):
        _verifier(tmp_path, key, scope=BROWSER_SCOPE).verify(
            token, epishu_id=EP, method="GET", origin=ORIGIN, path=PATH,
        )


def test_issuer_can_issue_browser_scope(tmp_path):
    key = Ed25519PrivateKey.generate()
    issuer = QatumIssuer(
        key, audience=AUD, current_epoch=lambda ep: 3,
        scope=BROWSER_SCOPE, ttl_s=60.0,
    )
    token = issuer.issue(EP, ORIGIN, "GET", PATH, now=1000.0, jti="j3")
    claims = _verifier(tmp_path, key, scope=BROWSER_SCOPE).verify(
        token, epishu_id=EP, method="GET", origin=ORIGIN, path=PATH,
    )
    assert claims.scope == BROWSER_SCOPE


def test_default_issuer_keeps_web_fetch_scope(tmp_path):
    key = Ed25519PrivateKey.generate()
    issuer = QatumIssuer(key, audience=AUD, current_epoch=lambda ep: 3, ttl_s=60.0)
    token = issuer.issue(EP, ORIGIN, "GET", PATH, now=1000.0, jti="j4")
    claims = _verifier(tmp_path, key).verify(
        token, epishu_id=EP, method="GET", origin=ORIGIN, path=PATH,
    )
    assert claims.scope == "web:fetch"


@pytest.mark.parametrize("bad", ["", "web fetch", "web\nfetch", "x" * 200, None])
def test_bad_scope_rejected_at_issue(bad):
    key = Ed25519PrivateKey.generate()
    with pytest.raises(QatumError, match="bad_scope"):
        issue_qatum(
            key, epishu_id=EP, incarnation_epoch=3, aud=AUD, exp=1060.0,
            jti="j5", method="GET", origin=ORIGIN, path=PATH, now=1000.0,
            scope=bad,
        )


@pytest.mark.parametrize("bad", ["", "web fetch", "x" * 200])
def test_bad_scope_rejected_at_issuer_config(bad):
    key = Ed25519PrivateKey.generate()
    with pytest.raises(IssuerError, match="scope"):
        QatumIssuer(key, audience=AUD, current_epoch=lambda ep: 3, scope=bad)
