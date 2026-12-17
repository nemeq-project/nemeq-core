"""Test factory for browserd.subur_child (no real browser)."""
from __future__ import annotations
from types import SimpleNamespace


class FakeWorker:
    def fetch(self, epishu, url, qatum, *, request_id=None, method="GET"):
        if url.endswith("/captcha"):
            from browserd.errors import BrowserError
            raise BrowserError("captcha_required", "captcha detected", http_status=409)
        return SimpleNamespace(status=200, final_url=url, title="Fake page", body=b"ok", truncated=False)


def make():
    return FakeWorker()
