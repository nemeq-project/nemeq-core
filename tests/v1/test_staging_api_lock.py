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
