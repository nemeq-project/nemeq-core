"""P0-1: Epishu carries either legacy zi/su or packageRef+packageDigest."""

from __future__ import annotations

import pytest

from apiserver.admission import admit
from apiserver.resources import Reject, validate_spec

ADMIN = {"name": "admin", "spec": {"subject": "root", "role": "admin",
                                   "scope": "*", "verbs": ["*"]}}
DIGEST = "sha256:" + "a" * 64


def test_package_epishu_admitted_without_zi_su() -> None:
    body = {"name": "golem", "spec": {"packageRef": "golem", "packageDigest": DIGEST}}
    d = admit("Epishu", body, verb="create", grants=[ADMIN], quotas=[], actor="root")
    assert d.allowed is True
    assert d.spec["packageRef"] == "golem"
    assert d.spec["packageDigest"] == DIGEST


def test_epishu_requires_legacy_or_package_pair() -> None:
    with pytest.raises(Reject) as exc:
        validate_spec("Epishu", {})
    assert exc.value.status == 422
    with pytest.raises(Reject):
        validate_spec("Epishu", {"packageRef": "golem"})
    with pytest.raises(Reject):
        validate_spec("Epishu", {"ziRef": "z"})


def test_package_digest_must_be_sha256() -> None:
    with pytest.raises(Reject):
        validate_spec("Epishu", {"packageRef": "golem", "packageDigest": "md5:bad"})
