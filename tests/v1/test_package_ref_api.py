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


def test_epishu_requires_exactly_one_pair() -> None:
    with pytest.raises(Reject) as exc:
        validate_spec("Epishu", {})
    assert exc.value.status == 422
    with pytest.raises(Reject):
        validate_spec("Epishu", {"packageRef": "golem"})
    with pytest.raises(Reject):
        validate_spec("Epishu", {"ziRef": "z"})
    with pytest.raises(Reject):
        validate_spec("Epishu", {
            "ziRef": "z", "suRef": "s",
            "packageRef": "golem", "packageDigest": DIGEST,
        })


def test_package_digest_must_be_sha256() -> None:
    with pytest.raises(Reject):
        validate_spec("Epishu", {"packageRef": "golem", "packageDigest": "md5:bad"})


def test_api_update_rejects_digest_change_on_active(monkeypatch) -> None:
    import pytest
    from apiserver.admission import Decision
    from apiserver.errors import Problem
    from apiserver.handlers import Api

    class Store:
        def get(self, key):
            return {
                "name": "golem",
                "spec": {"packageRef": "golem", "packageDigest": DIGEST,
                         "packageRevision": 1},
                "status": {"phase": "Active"},
            }

        def put(self, *args, **kwargs):
            raise AssertionError("active package must not be replaced")

    monkeypatch.setattr("apiserver.handlers.visible", lambda *a, **k: True)
    monkeypatch.setattr(
        "apiserver.handlers.admit",
        lambda *a, **k: Decision(
            allowed=True, status=200, reason="", detail="",
            spec={"packageRef": "golem", "packageDigest": "sha256:" + "b" * 64,
                  "packageRevision": 2},
            audit=None,
        ),
    )
    api = Api(Store(), lambda: [])
    with pytest.raises(Problem) as exc:
        api.update("epishus", "golem", {
            "metadata": {"name": "golem", "resourceVersion": "1"},
            "spec": {"packageRef": "golem", "packageDigest": "sha256:" + "b" * 64,
                     "packageRevision": 2},
        }, actor="admin")
    assert exc.value.status == 409
    assert exc.value.reason == "ReinstallRequiresStop"
