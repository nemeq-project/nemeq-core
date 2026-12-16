"""G16-R3: signed one-time web:fetch qatum."""

from __future__ import annotations

import base64
import tempfile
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


def _bad_signature_token(token: str) -> str:
    payload, sig = token.split(".", 1)
    raw = bytearray(base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)))
    raw[0] ^= 0x01
    bad = base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode("ascii")
    return payload + "." + bad


def _token(key, *, exp=1100.0, jti="j1", method="GET", origin="https://example.com",
           path="/a", epoch=3, epishu="awilu-1", aud="babu"):
    return issue_qatum(key, epishu_id=epishu, incarnation_epoch=epoch, aud=aud,
                       exp=exp, jti=jti, method=method, origin=origin, path=path,
                       now=min(1000.0, float(exp) - 1.0))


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
        v.verify(_bad_signature_token(_token(key)), epishu_id="awilu-1", method="GET", origin="https://example.com", path="/a")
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


def test_registry_non_string_entries_fail_closed(tmp_path):
    (tmp_path / "jti.json").write_text(json.dumps({"used": [None]}), encoding="utf-8")
    with pytest.raises(QatumError, match="registry_corrupt"):
        JtiRegistry(tmp_path / "jti.json")


def test_issue_without_now_checks_real_clock():
    key = Ed25519PrivateKey.generate()
    with pytest.raises(QatumError, match="expired"):
        issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=3, aud="babu",
                    exp=time.time() - 1, jti="j-exp", method="GET",
                    origin="https://example.com", path="/a")
    from egress.qatum import MAX_TTL_S
    with pytest.raises(QatumError, match="ttl_too_long"):
        issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=3, aud="babu",
                    exp=time.time() + MAX_TTL_S + 100, jti="j-ttl", method="GET",
                    origin="https://example.com", path="/a")
    # валидный без now — относительно текущего времени
    good = issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=3, aud="babu",
                       exp=time.time() + 60, jti="j-ok", method="GET",
                       origin="https://example.com", path="/a")
    v = QatumVerifier(key.public_key(), audience="babu", current_epoch=lambda ep: 3,
                      registry=JtiRegistry(tempfile.mkdtemp() + "/jti.json"))
    claims = v.verify(good, epishu_id="awilu-1", method="GET",
                      origin="https://example.com", path="/a")
    assert claims.jti == "j-ok"


import base64
import json
import threading


def _sign_payload(key, payload):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    from egress.qatum import _b64e
    return f"{_b64e(raw)}.{_b64e(key.sign(raw))}"


def test_jti_persists_after_restart(tmp_path):
    reg1 = JtiRegistry(tmp_path / "jti.json")
    reg1.use("j-restart")
    reg2 = JtiRegistry(tmp_path / "jti.json")
    with pytest.raises(QatumError, match="replay"):
        reg2.use("j-restart")


def test_jti_use_serialized_between_registries(tmp_path):
    """Гонка read-check-write: два экземпляра registry на одном файле."""
    reg_a = JtiRegistry(tmp_path / "jti.json")
    reg_b = JtiRegistry(tmp_path / "jti.json")
    barrier = threading.Barrier(2)
    results = []

    def worker(reg):
        barrier.wait(2)
        try:
            reg.use("race-jti")
            results.append("ok")
        except QatumError as exc:
            results.append(exc.code)

    t1 = threading.Thread(target=worker, args=(reg_a,))
    t2 = threading.Thread(target=worker, args=(reg_b,))
    t1.start(); t2.start(); t1.join(5); t2.join(5)
    assert sorted(results) == ["ok", "replay"], results
    data = json.loads((tmp_path / "jti.json").read_text())
    assert data["used"].count("race-jti") == 1


def test_exp_equal_now_ttl_and_nonfinite(tmp_path):
    key, v = _setup(tmp_path, now=1000.0)
    with pytest.raises(QatumError, match="expired"):
        v.verify(_token(key, exp=1000.0), epishu_id="awilu-1", method="GET",
                 origin="https://example.com", path="/a")
    from egress.qatum import MAX_TTL_S, issue_qatum
    with pytest.raises(QatumError, match="ttl_too_long"):
        issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=3, aud="babu",
                    exp=1000.0 + MAX_TTL_S + 1, jti="j1", method="GET",
                    origin="https://example.com", path="/a", now=1000.0)
    payload = {"epishu_id": "awilu-1", "incarnation_epoch": 3, "aud": "babu",
               "exp": float("nan"), "jti": "j1", "scope": "web:fetch", "method": "GET",
               "origin": "https://example.com",
               "request_hash": request_hash("GET", "https://example.com", "/a")}
    with pytest.raises(QatumError, match="malformed"):
        v.verify(_sign_payload(key, payload), epishu_id="awilu-1", method="GET",
                 origin="https://example.com", path="/a")
    payload["exp"] = 1100.0 + MAX_TTL_S
    with pytest.raises(QatumError, match="ttl_too_long"):
        v.verify(_sign_payload(key, payload), epishu_id="awilu-1", method="GET",
                 origin="https://example.com", path="/a")


def test_bad_jti_rejected(tmp_path):
    key, v = _setup(tmp_path)
    from egress.qatum import issue_qatum
    base = {"epishu_id": "awilu-1", "incarnation_epoch": 3, "aud": "babu",
            "exp": 1100.0, "scope": "web:fetch", "method": "GET",
            "origin": "https://example.com",
            "request_hash": request_hash("GET", "https://example.com", "/a")}
    for bad in ("", "has space", "x" * 200):
        payload = dict(base, jti=bad)
        with pytest.raises(QatumError, match="malformed"):
            v.verify(_sign_payload(key, payload), epishu_id="awilu-1", method="GET",
                     origin="https://example.com", path="/a")
    with pytest.raises(QatumError, match="missing_claim"):
        issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=3, aud="babu",
                    exp=1100.0, jti="", method="GET",
                    origin="https://example.com", path="/a", now=1000.0)


def test_bad_public_key_rejected(tmp_path):
    from egress.qatum import load_public_key
    p = tmp_path / "bad.pub"
    p.write_bytes(b"not-a-key")
    with pytest.raises(QatumError, match="bad_key"):
        load_public_key(p)


def test_query_fragment_rejected(tmp_path):
    for path in ("/a?x=1", "/a#frag"):
        with pytest.raises(QatumError):
            request_hash("GET", "https://example.com", path)
    key, _ = _setup(tmp_path)
    with pytest.raises(QatumError):
        _token(key, path="/a?x=1")


def test_canonical_origin_and_path(tmp_path):
    key, v = _setup(tmp_path)
    from egress.qatum import issue_qatum, canonical_origin, canonical_path
    assert canonical_origin("https://Example.COM.") == "https://example.com"
    assert canonical_path("") == "/"
    for bad in ("http://example.com", "https://example.com:443", "https://1.2.3.4",
                "https://user@example.com", "https://example.com/x"):
        with pytest.raises(QatumError):
            canonical_origin(bad)
    token = issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=3, aud="babu",
                        exp=1100.0, jti="jcanon", method="GET",
                        origin="https://Example.COM.", path="", now=1000.0)
    claims = v.verify(token, epishu_id="awilu-1", method="GET",
                      origin="https://Example.COM.", path="/")
    assert claims.origin == "https://example.com"
