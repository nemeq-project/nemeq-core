"""30 HTTP ``/healthz`` calls must never trigger a full store scan.

``massaru.store_fsck`` is imported at module load time (before any
monkeypatching) so the attribute replaced below is the real one.
"""

from __future__ import annotations

import massaru.store
import massaru.store_fsck  # noqa: F401  (import before patching)

from tests.p0.test_accept_v06 import live_server, http_get


def _scan_boom(*args, **kwargs):
    raise AssertionError("full store scan")


def test_thirty_http_healthz_calls_do_not_scan(tmp_path, monkeypatch):
    srv, store, r, thread = live_server(tmp_path)
    try:
        # Startup scan is done; from here on any scan is a failure.
        monkeypatch.setattr(massaru.store, "scan_store", _scan_boom,
                            raising=False)
        monkeypatch.setattr(massaru.store_fsck, "verify", _scan_boom,
                            raising=False)

        for _ in range(30):
            code, body = http_get(srv)
            assert code == 200
            assert body["fsck"] == "clean"
            assert body["rev"] == 0
            assert isinstance(body["last_hash"], str)
            assert body["last_hash"]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
        store.close()
