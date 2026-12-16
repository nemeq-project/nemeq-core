"""G16-R3: signed one-time web:fetch qatum."""

from __future__ import annotations

import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from egress.qatum import (JtiRegistry, QatumError, QatumVerifier, QatumClaims,
                          issue_qatum, request_hash)


def _setup(tmp_path, epoch=3, now=1000.0):
    key = Ed25519PrivateKey.generate()
    verifier = QatumVerifier(key.public_key(), audience="babu",
                             current_epoch=lambda ep: epoch,
                             registry=JtiRegistry(tmp_path / "jti.json"),
                             clock=lambda: now)
    return key, verifier


def _token(key, *, exp=1100.0, jti="j1", method="GET", origin="https://example.com",
           path="/a", epoch=3, epishu="awilu-1", aud="babu"):
    return issue_qatum(key, epishu_id=epishu, incarnation_epoch=epoch, aud=aud,
                       exp=exp, jti=jti, method=method, origin=origin, path=path)


def test_valid_qatum_claims_and_replay(tmp_path):
    key, v = _setup(tmp_path)
    token = _token(key)
    c = v.verify(token, epishu_id="awilu-1", method="GET",
                 origin="https://example.com", path="/a")
    assert isinstance(c, QatumClaims) and c.scope == "web:fetch"
    with pytest.raises(QatumError, match="replay"):
        v.verify(token, epishu_id="awilu-1", method="GET",
                 origin="https://example.com", path="/a")


def test_bad_signature_expired_audience_and_method(tmp_path):
    key, v = _setup(tmp_path)
    with pytest.raises(QatumError, match="bad_signature"):
        v.verify(_token(key)[:-2] + "AA", epishu_id="awilu-1", method="GET", origin="https://example.com", path="/a")
    with pytest.raises(QatumError, match="expired"):
        v.verify(_token(key, exp=999.0), epishu_id="awilu-1", method="GET", origin="https://example.com", path="/a")
    with pytest.raises(QatumError, match="bad_audience"):
        v.verify(_token(key, aud="other"), epishu_id="awilu-1", method="GET", origin="https://example.com", path="/a")
    with pytest.raises(QatumError, match="bad_method"):
        v.verify(_token(key, method="POST"), epishu_id="awilu-1", method="GET", origin="https://example.com", path="/a")


def test_stale_epoch_bad_binding_and_request_hash(tmp_path):
    key, v = _setup(tmp_path, epoch=3)
    with pytest.raises(QatumError, match="stale_epoch"):
        v.verify(_token(key, epoch=2), epishu_id="awilu-1", method="GET", origin="https://example.com", path="/a")
    with pytest.raises(QatumError, match="bad_binding"):
        v.verify(_token(key), epishu_id="awilu-1", method="GET", origin="https://evil.example", path="/a")
    with pytest.raises(QatumError, match="bad_request_hash"):
        v.verify(_token(key), epishu_id="awilu-1", method="GET", origin="https://example.com", path="/b")
    with pytest.raises(QatumError, match="bad_epishu"):
        v.verify(_token(key), epishu_id="awilu-2", method="GET", origin="https://example.com", path="/a")


def test_revoked_jti(tmp_path):
    key, v = _setup(tmp_path)
    v.revoked_jti.add("j1")
    with pytest.raises(QatumError, match="revoked"):
        v.verify(_token(key), epishu_id="awilu-1", method="GET", origin="https://example.com", path="/a")


def test_corrupt_registry_fails_closed(tmp_path):
    (tmp_path / "jti.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(QatumError, match="registry_unavailable"):
        JtiRegistry(tmp_path / "jti.json")
