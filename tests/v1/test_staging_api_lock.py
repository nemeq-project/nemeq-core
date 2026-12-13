"""The API side must take the same staging lock as CLI remove/GC."""

from __future__ import annotations

import threading
from pathlib import Path

from apiserver.handlers import Api


def test_api_guard_uses_shared_staging_lock(tmp_path: Path) -> None:
    api = Api(object(), lambda: [], staging_root=tmp_path)
    done = threading.Event()

    def worker() -> None:
        with api._staging_guard():
            done.set()

    with api._staging_guard():
        thread = threading.Thread(target=worker)
        thread.start()
        assert not done.wait(0.2)  # server-side API mutation is blocked
    assert done.wait(2.0)
    thread.join(timeout=2.0)


def test_api_without_staging_root_is_explicit_noop() -> None:
    api = Api(object(), lambda: [])
    with api._staging_guard():
        pass


def test_resolve_staging_root_rejects_mismatch(monkeypatch, tmp_path: Path) -> None:
    import pytest

    from massaru.staging import StagingRootMismatch, resolve_staging_root

    monkeypatch.setenv("NEMEQ_STAGING_ROOT", str(tmp_path / "server"))
    with pytest.raises(StagingRootMismatch):
        resolve_staging_root(tmp_path / "other")
    assert resolve_staging_root(tmp_path / "server") == tmp_path / "server"


def test_api_requires_staged_digest_inside_lock(
    monkeypatch, tmp_path: Path
) -> None:
    import json
    import pytest

    from apiserver.errors import Problem
    from massaru.staging import package_path

    api = Api(object(), lambda: [], staging_root=tmp_path)
    digest = "sha256:" + "a" * 64
    with pytest.raises(Problem) as exc:
        api._require_staged({"packageDigest": digest})
    assert exc.value.status == 409

    target = package_path(tmp_path, digest)
    (target / "package").mkdir(parents=True)
    (target / "meta.json").write_text(
        json.dumps({"digest": digest}), encoding="utf-8"
    )
    api._require_staged({"packageDigest": digest})

    monkeypatch.setenv("NEMEQ_STAGING_REQUIRE_DIGEST", "1")
    with pytest.raises(Problem):
        api._require_staged({})


def test_replace_status_rejects_package_digest(
    monkeypatch, tmp_path: Path
) -> None:
    import pytest

    from apiserver.errors import Problem

    class Store:
        def get(self, key):
            return {"name": "e", "spec": {}, "status": {}}

        def put(self, *args, **kwargs):
            raise AssertionError("status.packageDigest must not reach store")

    api = Api(Store(), lambda: [], staging_root=tmp_path)
    monkeypatch.setattr("apiserver.handlers.visible", lambda *a, **k: True)
    with pytest.raises(Problem) as exc:
        api.replace_status(
            "epishus", "e",
            {"status": {"packageDigest": "sha256:" + "a" * 64}},
            actor="admin",
        )
    assert exc.value.status == 422


def test_replace_status_rejects_phase(monkeypatch, tmp_path: Path) -> None:
    import pytest

    from apiserver.errors import Problem

    class Store:
        def get(self, key):
            return {"name": "e", "spec": {}, "status": {"phase": "Active"}}

        def put(self, *args, **kwargs):
            raise AssertionError("status.phase must not reach store")

    api = Api(Store(), lambda: [], staging_root=tmp_path)
    monkeypatch.setattr("apiserver.handlers.visible", lambda *a, **k: True)
    with pytest.raises(Problem) as exc:
        api.replace_status(
            "epishus", "e", {"status": {"phase": "Done"}}, actor="admin"
        )
    assert exc.value.status == 422
    assert exc.value.reason == "ProtectedStatusField"


def test_replace_status_allows_controller_phase(monkeypatch, tmp_path: Path) -> None:
    """store-unify: актор-контроллер (massaru) вправе писать phase.

    Обычный admin по-прежнему получает 422 (см. тест выше): phase — только
    контроллер, но контроллеру через API она нужна (massaru serve --api-url).
    """
    class Store:
        def get(self, key):
            return {"name": "e", "spec": {}, "status": {"phase": "Active"}}

        def put(self, *args, **kwargs):
            return {"name": "e", "spec": {}, "status": kwargs.get("body", {}).get("status", {})}

    api = Api(Store(), lambda: [], staging_root=tmp_path)
    monkeypatch.setattr("apiserver.handlers.visible", lambda *a, **k: True)
    got = api.replace_status(
        "epishus", "e", {"status": {"phase": "Ready"}}, actor="massaru"
    )
    assert got is not None
