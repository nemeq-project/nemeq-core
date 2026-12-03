"""T4.2: Ed25519 leases."""

from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from massaru.lease import (
    ExpiredLease, InvalidLease, StaleEpoch, StaleGeneration, StalePackage,
    make_lease, verify_lease,
)


def _key():
    priv = Ed25519PrivateKey.generate()
    return priv, priv.public_key()


def _lease(priv, **over):
    data = dict(actor="massaru", subject_key="golem", epishu="golem",
                session_id="s1", epoch=3, runtime_generation=2,
                package_revision=1, request_id="r1", ttl_s=300, now=1000.0)
    data.update(over)
    return make_lease(priv, **data)


def test_sign_and_verify():
    priv, pub = _key()
    lease = _lease(priv)
    assert verify_lease(lease, pub, subject_key="golem", epoch=3,
                        runtime_generation=2, package_revision=1,
                        now=1001.0) == lease
    assert base64.b64decode(lease.to_dict()["signature"]) == lease.signature


def test_tamper_rejected():
    priv, pub = _key()
    from dataclasses import replace
    lease = replace(_lease(priv), epoch=4)
    with pytest.raises(InvalidLease):
        verify_lease(lease, pub, subject_key="golem", epoch=4,
                     runtime_generation=2, package_revision=1, now=1001.0)


@pytest.mark.parametrize("field,exc", [
    ("subject_key", InvalidLease), ("epoch", StaleEpoch),
    ("runtime_generation", StaleGeneration), ("package_revision", StalePackage),
])
def test_claims_mismatch(field, exc):
    priv, pub = _key()
    lease = _lease(priv)
    kwargs = dict(subject_key="golem", epoch=3, runtime_generation=2,
                  package_revision=1, now=1001.0)
    kwargs[field] = 99 if field != "subject_key" else "other"
    with pytest.raises(exc):
        verify_lease(lease, pub, **kwargs)


def test_expiry_and_bad_ttl():
    priv, pub = _key()
    lease = _lease(priv, ttl_s=1, now=1000.0)
    with pytest.raises(ExpiredLease):
        verify_lease(lease, pub, subject_key="golem", epoch=3,
                     runtime_generation=2, package_revision=1, now=1002.0)
    with pytest.raises(InvalidLease):
        _lease(priv, ttl_s=0)


def test_wrong_public_key_rejected():
    """Подпись чужим ключом → InvalidLease (не путать с tamper тела)."""
    priv, _ = _key()
    _, other_pub = _key()
    lease = _lease(priv)
    with pytest.raises(InvalidLease):
        verify_lease(lease, other_pub, subject_key="golem", epoch=3,
                     runtime_generation=2, package_revision=1, now=1001.0)


def test_expiry_boundary_is_exclusive():
    """В момент expiry лиз истёк (строгая граница)."""
    priv, pub = _key()
    lease = _lease(priv, ttl_s=1, now=1000.0)
    with pytest.raises(ExpiredLease):
        verify_lease(lease, pub, subject_key="golem", epoch=3,
                     runtime_generation=2, package_revision=1, now=1001.0)
