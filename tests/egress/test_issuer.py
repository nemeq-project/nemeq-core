"""Тесты egress.issuer. Реальный API: QatumVerifier(pub, audience=,
current_epoch=, registry=), verify(token, epishu_id=, method=, origin=, path=)."""
from __future__ import annotations

import base64
import math
import os
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from egress.issuer import IssuerError, QatumIssuer, issue_for_request, load_private_key
from egress.qatum import MAX_TTL_S, JtiRegistry, QatumError, QatumVerifier, issue_qatum, request_hash

AUD = "capd.nemeq"
EID = "epishu-0000000000000001"
ORIGIN = "https://capd.nemeq"
PATH = "/v1/things"
EPOCH = 1
NO_ENC = serialization.NoEncryption()


def _epoch_fn(value: int = EPOCH):
    def fn(epishu_id: str) -> int:
        return value
    return fn


def _raw(priv) -> bytes:
    return priv.private_bytes(serialization.Encoding.Raw,
                              serialization.PrivateFormat.Raw, NO_ENC)


class EpochSpy:
    def __init__(self, value: int = EPOCH):
        self.value = value
        self.calls: list[str] = []

    def __call__(self, epishu_id: str) -> int:
        self.calls.append(epishu_id)
        return self.value


def make_issuer(priv, **kw) -> QatumIssuer:
    kw.setdefault("audience", AUD)
    kw.setdefault("current_epoch", _epoch_fn())
    return QatumIssuer(priv, **kw)


class _VerifyAdapter:
    """verify(token) с фиксированным binding теста (EID/ORIGIN/PATH/GET)."""

    def __init__(self, verifier):
        self._verifier = verifier

    def verify(self, token):
        return self._verifier.verify(
            token, epishu_id=EID, method="GET", origin=ORIGIN, path=PATH
        )


def make_verifier(tmp_path, pub, epoch_value: int = EPOCH):
    reg = JtiRegistry(str(tmp_path / "jti.db"))
    ver = QatumVerifier(pub, audience=AUD,
                        current_epoch=_epoch_fn(epoch_value), registry=reg)
    return _VerifyAdapter(ver), reg


def claim(claims, name):
    return claims[name] if isinstance(claims, dict) else getattr(claims, name)


def has_claim(claims, name) -> bool:
    return name in claims if isinstance(claims, dict) else hasattr(claims, name)


def epoch_of(claims):
    for name in ("epoch", "incarnation_epoch"):
        if has_claim(claims, name):
            return claim(claims, name)
    raise AssertionError("no epoch claim")


@pytest.fixture
def priv() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def pub(priv):
    return priv.public_key()


def test_roundtrip_claims_and_replay(tmp_path, priv, pub):
    spy = EpochSpy()
    iss = QatumIssuer(priv, audience=AUD, current_epoch=spy)
    ver, _ = make_verifier(tmp_path, pub)
    token = iss.issue(EID, ORIGIN, "GET", PATH)
    claims = ver.verify(token)
    assert claim(claims, "epishu_id") == EID
    assert int(epoch_of(claims)) == EPOCH
    assert claim(claims, "aud") == AUD
    assert claim(claims, "method") == "GET"
    assert claim(claims, "origin") == ORIGIN
    assert claim(claims, "request_hash") == request_hash("GET", ORIGIN, PATH)
    assert has_claim(claims, "scope")
    assert spy.calls == [EID]
    with pytest.raises(QatumError) as ei:
        ver.verify(token)
    assert "replay" in ei.value.code


@pytest.mark.parametrize("bad", [0, -5, MAX_TTL_S + 1, math.nan, math.inf])
def test_bad_ttl_init(bad):
    with pytest.raises(IssuerError) as ei:
        make_issuer(Ed25519PrivateKey.generate(), ttl_s=bad)
    assert ei.value.code == "invalid_config"


@pytest.mark.parametrize("bad", [0, MAX_TTL_S + 1, -1.0, math.nan, math.inf, True])
def test_bad_ttl_issue(priv, bad):
    iss = make_issuer(priv)
    with pytest.raises(IssuerError) as ei:
        iss.issue(EID, ORIGIN, "GET", PATH, ttl_s=bad)
    assert ei.value.code == "invalid_ttl"


def test_expired_verify(priv, pub, tmp_path):
    iss = QatumIssuer(priv, audience=AUD, current_epoch=_epoch_fn(),
                      clock=lambda: time.time() - 10_000, ttl_s=60)
    ver, _ = make_verifier(tmp_path, pub)
    token = iss.issue(EID, ORIGIN, "GET", PATH)
    with pytest.raises(QatumError) as ei:
        ver.verify(token)
    assert "exp" in ei.value.code


def test_epoch_called_with_epishu(priv):
    spy = EpochSpy()
    make_issuer(priv, current_epoch=spy).issue(EID, ORIGIN, "GET", PATH)
    assert spy.calls == [EID]


def _boom(epishu_id: str):
    raise RuntimeError("epoch backend down")


@pytest.mark.parametrize("fn", [_boom, lambda e: None, lambda e: True,
                                lambda e: -1, lambda e: "1"])
def test_epoch_unavailable(priv, fn):
    iss = QatumIssuer(priv, audience=AUD, current_epoch=fn)
    with pytest.raises(IssuerError) as ei:
        iss.issue(EID, ORIGIN, "GET", PATH)
    assert ei.value.code == "epoch_unavailable"


def test_epoch_override(priv, pub, tmp_path):
    iss = make_issuer(priv)
    ok_dir = tmp_path / "ok"; ok_dir.mkdir()
    old_dir = tmp_path / "old"; old_dir.mkdir()
    # future epoch: verifier (G16) принимает, stale epoch — отвергает
    token = iss.issue(EID, ORIGIN, "GET", PATH, incarnation_epoch=EPOCH + 1)
    ver_new, _ = make_verifier(ok_dir, pub, EPOCH + 1)
    assert int(epoch_of(ver_new.verify(token))) == EPOCH + 1
    ver_old, _ = make_verifier(old_dir, pub, EPOCH + 2)
    with pytest.raises(QatumError) as ei:
        ver_old.verify(token)
    assert "stale_epoch" in ei.value.code


@pytest.mark.parametrize("bad", [True, -1, "2", 1.5])
def test_epoch_override_invalid(priv, bad):
    iss = make_issuer(priv)
    with pytest.raises(IssuerError) as ei:
        iss.issue(EID, ORIGIN, "GET", PATH, incarnation_epoch=bad)
    assert ei.value.code == "epoch_unavailable"


def test_jti_unique_by_default(priv):
    iss = make_issuer(priv)
    assert len({iss.jti_factory() for _ in range(200)}) == 200


def test_jti_distinct_tokens(priv):
    iss = make_issuer(priv)
    assert iss.issue(EID, ORIGIN, "GET", PATH) != iss.issue(EID, ORIGIN, "GET", PATH)


def test_jti_factory_used(priv):
    seen: list[str] = []

    def factory() -> str:
        j = f"jti-{len(seen)}"
        seen.append(j)
        return j

    iss = make_issuer(priv, jti_factory=factory)
    iss.issue(EID, ORIGIN, "GET", PATH)
    iss.issue(EID, ORIGIN, "GET", PATH)
    assert seen == ["jti-0", "jti-1"]


@pytest.mark.parametrize("bad", ["", " ", "a b", "  ok  ", "\t", "\n", "x" * 65, 123])
def test_bad_jti(priv, bad):
    iss = make_issuer(priv)
    with pytest.raises(IssuerError) as ei:
        iss.issue(EID, ORIGIN, "GET", PATH, jti=bad)
    assert ei.value.code == "bad_jti"


def test_jti_factory_invalid_result(priv):
    iss = make_issuer(priv, jti_factory=lambda: "")
    with pytest.raises(IssuerError) as ei:
        iss.issue(EID, ORIGIN, "GET", PATH)
    assert ei.value.code == "bad_jti"


def test_jti_factory_not_callable(priv):
    with pytest.raises(IssuerError) as ei:
        make_issuer(priv, jti_factory=42)
    assert ei.value.code == "invalid_config"


def _write_key(tmp_path, name: str, data: bytes, mode: int = 0o600):
    p = tmp_path / name
    p.write_bytes(data)
    os.chmod(p, mode)
    return p


def test_load_pem_roundtrip(tmp_path):
    priv = Ed25519PrivateKey.generate()
    pem = priv.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.PKCS8, NO_ENC)
    loaded = load_private_key(_write_key(tmp_path, "k.pem", pem))
    assert _raw(loaded) == _raw(priv)


def test_load_raw_b64_roundtrip(tmp_path):
    priv = Ed25519PrivateKey.generate()
    seed = _raw(priv)
    loaded = load_private_key(_write_key(tmp_path, "k.b64", base64.b64encode(seed)))
    assert _raw(loaded) == seed


def test_load_missing_key(tmp_path):
    with pytest.raises(IssuerError) as ei:
        load_private_key(tmp_path / "absent.pem")
    assert ei.value.code == "key_unavailable"


def test_load_directory(tmp_path):
    d = tmp_path / "dir"; d.mkdir()
    with pytest.raises(IssuerError) as ei:
        load_private_key(d)
    assert ei.value.code == "bad_key"


def test_load_corrupt_pem(tmp_path):
    p = _write_key(tmp_path, "k.pem",
                   b"-----BEGIN PRIVATE KEY-----\nZm9v\n-----END PRIVATE KEY-----\n")
    with pytest.raises(IssuerError) as ei:
        load_private_key(p)
    assert ei.value.code == "bad_key"


def test_load_not_base64(tmp_path):
    p = _write_key(tmp_path, "k", b"\x00\xff not base64!!")
    with pytest.raises(IssuerError) as ei:
        load_private_key(p)
    assert ei.value.code == "bad_key"


def test_load_non_ed25519(tmp_path):
    ec_key = ec.generate_private_key(ec.SECP256R1())
    pem = ec_key.private_bytes(serialization.Encoding.PEM,
                               serialization.PrivateFormat.PKCS8, NO_ENC)
    p = _write_key(tmp_path, "ec.pem", pem)
    with pytest.raises(IssuerError) as ei:
        load_private_key(p)
    assert ei.value.code == "bad_key"


def test_load_mode_wide(tmp_path):
    priv = Ed25519PrivateKey.generate()
    p = _write_key(tmp_path, "k", base64.b64encode(_raw(priv)), mode=0o644)
    with pytest.raises(IssuerError) as ei:
        load_private_key(p)
    assert ei.value.code == "bad_key_mode"


def test_load_symlink(tmp_path):
    priv = Ed25519PrivateKey.generate()
    real = _write_key(tmp_path, "real", base64.b64encode(_raw(priv)))
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(IssuerError) as ei:
        load_private_key(link)
    assert ei.value.code == "bad_key"


def test_no_secret_in_errors(tmp_path):
    priv = Ed25519PrivateKey.generate()
    seed_b64 = base64.b64encode(_raw(priv)).decode()
    p = _write_key(tmp_path, "secret-material.pem", b"junk-not-key")
    with pytest.raises(IssuerError) as ei:
        load_private_key(p)
    msg = str(ei.value)
    assert seed_b64 not in msg and "junk-not-key" not in msg and str(p) not in msg


def test_repr_hides_key(priv):
    seed_b64 = base64.b64encode(_raw(priv)).decode()
    r = repr(make_issuer(priv))
    assert seed_b64 not in r and "private" not in r.lower()


@pytest.mark.parametrize("bad", ["", "   ", None, 42])
def test_audience_required(priv, bad):
    with pytest.raises(IssuerError) as ei:
        QatumIssuer(priv, audience=bad, current_epoch=_epoch_fn())
    assert ei.value.code == "invalid_config"


def test_issue_for_request(tmp_path, priv, pub):
    iss = make_issuer(priv)
    ver, _ = make_verifier(tmp_path, pub)
    token = issue_for_request(iss, EID, method="GET", origin=ORIGIN, path=PATH)
    claims = ver.verify(token)
    assert claim(claims, "epishu_id") == EID
    assert claim(claims, "method") == "GET"
    assert claim(claims, "origin") == ORIGIN
    assert claim(claims, "request_hash") == request_hash("GET", ORIGIN, PATH)


@pytest.mark.parametrize("method,origin,path", [
    ("BAD METHOD", ORIGIN, PATH),
    ("GET", "https://ex ample.invalid", PATH),
    ("GET", ORIGIN, "relative-path"),
])
def test_qatum_error_code_propagates(priv, method, origin, path):
    iss = make_issuer(priv)
    now = time.time()
    with pytest.raises(QatumError) as qe:
        issue_qatum(priv, epishu_id=EID, incarnation_epoch=EPOCH, aud=AUD,
                    exp=now + 60, jti="propagation-jti", method=method,
                    origin=origin, path=path, now=now)
    with pytest.raises(IssuerError) as ie:
        iss.issue(EID, origin, method, path)
    assert ie.value.code == qe.value.code


def test_load_private_key_uses_nofollow_and_same_fd(tmp_path, monkeypatch):
    """Ключ открывается с O_NOFOLLOW, проверка fstat и чтение — тот же дескриптор."""
    priv = Ed25519PrivateKey.generate()
    path = _write_key(tmp_path, "same-fd", base64.b64encode(_raw(priv)))
    real_open, real_fstat = os.open, os.fstat
    seen: dict[str, object] = {}

    def spy_open(p, flags, *args, **kwargs):
        seen["flags"] = flags
        fd = real_open(p, flags, *args, **kwargs)
        seen["fd"] = fd
        return fd

    fds: list[int] = []

    def spy_fstat(fd):
        fds.append(fd)
        return real_fstat(fd)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "fstat", spy_fstat)
    key = load_private_key(path)
    assert isinstance(key, Ed25519PrivateKey)
    assert int(seen["flags"]) & getattr(os, "O_NOFOLLOW", 0), "нужен O_NOFOLLOW"
    assert fds and fds[0] == seen["fd"], "fstat должен быть на том же fd, что и open"


def test_huge_int_ttl_and_now_are_issuer_errors(priv):
    """Огромные int (10**10000) не должны ронять OverflowError — только IssuerError."""
    with pytest.raises(IssuerError) as ei:
        QatumIssuer(priv, audience=AUD, current_epoch=_epoch_fn(), ttl_s=10**10000)
    assert ei.value.code == "invalid_config"
    iss = make_issuer(priv)
    with pytest.raises(IssuerError) as ei:
        iss.issue(EID, ORIGIN, "GET", PATH, ttl_s=10**10000)
    assert ei.value.code == "invalid_ttl"
    with pytest.raises(IssuerError) as ei:
        iss.issue(EID, ORIGIN, "GET", PATH, now=10**10000)
    assert ei.value.code == "invalid_ttl"
