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
    for bad in ("md5:bad", "sha256:bad", "sha256:" + "A" * 64):
        with pytest.raises(Reject):
            validate_spec("Epishu", {"packageRef": "golem", "packageDigest": bad})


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


def test_api_reinstall_policy_handles_type_transition_and_revision() -> None:
    from apiserver.handlers import Api

    digest_a = "sha256:" + "a" * 64
    digest_b = "sha256:" + "b" * 64
    pkg = {"packageRef": "golem", "packageDigest": digest_a,
           "packageRevision": 1}
    legacy = {"ziRef": "z", "suRef": "s"}
    active = {"spec": pkg, "status": {"phase": "Active"}}
    done = {"spec": pkg, "status": {"phase": "Done"}}

    # legacy <-> package via update is not a silent install.
    assert Api._check_reinstall(active, {"packageRef": "golem",
                                        "packageDigest": digest_b,
                                        "packageRevision": 2})[1] == "ReinstallRequiresStop"
    type_change = Api._check_reinstall({"spec": legacy, "status": {"phase": "Done"}},
                                       {"packageRef": "golem",
                                        "packageDigest": digest_a,
                                        "packageRevision": 2})
    assert type_change[1] == "SpecTypeChange"

    # package->package requires exactly +1 when digest changes.
    assert Api._check_reinstall(done, {"packageRef": "golem",
                                       "packageDigest": digest_b,
                                       "packageRevision": 3})[1] == "PackageRevisionMustIncrease"
    assert Api._check_reinstall(done, {"packageRef": "golem",
                                       "packageDigest": digest_b,
                                       "packageRevision": 2}) is None

    # revision cannot move without a package change.
    assert Api._check_reinstall(done, {"packageRef": "golem",
                                       "packageDigest": digest_a,
                                       "packageRevision": 2})[1] == "RevisionChangeWithoutPackage"
    legacy_done = {"spec": {"ziRef": "z", "suRef": "s", "packageRevision": 1},
                   "status": {"phase": "Done"}}
    assert Api._check_reinstall(legacy_done, {"ziRef": "z", "suRef": "s",
                                              "packageRevision": 2})[1] == (
        "RevisionChangeWithoutPackage"
    )


def test_create_rejects_user_status(monkeypatch) -> None:
    import pytest
    from apiserver.admission import Decision
    from apiserver.errors import Problem
    from apiserver.handlers import Api

    monkeypatch.setattr(
        "apiserver.handlers.admit",
        lambda *a, **k: Decision(True, 200, "", "", {"ziRef": "z", "suRef": "s"}, None),
    )
    api = Api(object(), lambda: [])
    with pytest.raises(Problem) as exc:
        api.create("epishus", {
            "metadata": {"name": "e"},
            "spec": {"ziRef": "z", "suRef": "s"},
            "status": {"phase": "Done"},
        }, actor="admin")
    assert exc.value.status == 422
    assert exc.value.reason == "ProtectedStatusField"


def test_update_uses_fresh_status_and_requires_cas(monkeypatch) -> None:
    import pytest
    from apiserver.admission import Decision
    from apiserver.errors import Problem
    from apiserver.handlers import Api

    old = {"name": "e", "spec": {"ziRef": "z", "suRef": "s"},
           "status": {"phase": "Done"}}
    current = {"name": "e", "spec": {"ziRef": "z", "suRef": "s"},
               "status": {"phase": "Active"}}
    reads = [old, current]
    written = {}

    class Store:
        def get(self, key):
            return reads.pop(0) if reads else current

        def put(self, key, value, **kwargs):
            written.update(value)
            return {"name": "e", **value, "resourceVersion": "2"}

    monkeypatch.setattr("apiserver.handlers.visible", lambda *a, **k: True)
    monkeypatch.setattr(
        "apiserver.handlers.admit",
        lambda *a, **k: Decision(True, 200, "", "", {"ziRef": "z", "suRef": "s"}, None),
    )
    api = Api(Store(), lambda: [])
    api.update("epishus", "e", {
        "metadata": {"name": "e", "resourceVersion": "1"},
        "spec": {"ziRef": "z", "suRef": "s"},
    }, actor="admin")
    assert written["status"]["phase"] == "Active"

    reads[:] = [old, current]
    with pytest.raises(Problem) as exc:
        api.update("epishus", "e", {
            "metadata": {"name": "e"},
            "spec": {"ziRef": "z", "suRef": "s"},
        }, actor="admin")
    assert exc.value.reason == "ResourceVersionRequired"


def test_create_package_revision_must_be_one(monkeypatch) -> None:
    import pytest
    from apiserver.admission import Decision
    from apiserver.errors import Problem
    from apiserver.handlers import Api

    written = {}

    class Store:
        def put(self, key, value, **kwargs):
            written.update(value)
            return {"name": "golem", **value, "resourceVersion": "1"}

    monkeypatch.setattr(
        "apiserver.handlers.admit",
        lambda *a, **k: Decision(
            True, 200, "", "", {
                "packageRef": "golem", "packageDigest": DIGEST,
                "packageRevision": 9,
            }, None,
        ),
    )
    api = Api(Store(), lambda: [])
    with pytest.raises(Problem) as exc:
        api.create("epishus", {
            "metadata": {"name": "golem"},
            "spec": {"packageRef": "golem", "packageDigest": DIGEST,
                     "packageRevision": 9},
        }, actor="admin")
    assert exc.value.status == 422
    assert exc.value.reason == "PackageRevisionMustStartAtOne"


def test_k8s_envelope_admitted_for_package_epishu() -> None:
    """nqctl apply --digest шлёт {kind, metadata.name, spec} — admission обязан принять (core#94)."""
    body = {
        "apiVersion": "nemeq.io/v1alpha1",
        "kind": "Epishu",
        "metadata": {"name": "golem"},
        "spec": {"packageRef": "golem", "packageDigest": DIGEST},
    }
    d = admit("Epishu", body, verb="create", grants=[ADMIN], quotas=[], actor="root")
    assert d.allowed is True
    assert d.spec["packageRef"] == "golem"
    assert d.spec["packageDigest"] == DIGEST
