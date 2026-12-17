"""G22-R2: browser worker — qatum, SSRF-подресурсы, капча, size-cap, PDF/zip."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from browserd.engine import PageData
from browserd.errors import BrowserError
from browserd.guard import DestinationGuard
from browserd.pool import BrowserPool
from browserd.worker import BrowserWorker
from egress.ledger import EgressLedger
from egress.policy import Decision
from egress.qatum import QatumError

URL = "https://example.com/page"


class _Policy:
    def __init__(self, allowed=("https://example.com",)):
        self.allowed = set(allowed)

    def authorize(self, epishu_id, origin, method):
        if origin in self.allowed and method in ("GET", "HEAD"):
            return Decision(True, "allowed", f"web:{origin[8:]}", 4)
        return Decision(False, "not_allowed", version=4)

    def assigned_group(self, epishu_id):
        return "web"


class _Verifier:
    def __init__(self, error: str | None = None):
        self.error = error
        self.calls = []

    def verify(self, token, **kwargs):
        self.calls.append((token, kwargs))
        if self.error:
            raise QatumError(self.error)
        return None


class _Session:
    def __init__(self, page: PageData, events, fail=None):
        self.page = page
        self.events = list(events)
        self.fail = fail
        self.context = None
        self.closed = False
        self.fetch_args = None

    def set_context(self, epishu_id, request_id):
        self.context = (epishu_id, request_id)

    def fetch(self, url, *, on_request, max_bytes, timeout_s):
        self.fetch_args = {"url": url, "max_bytes": max_bytes, "timeout_s": timeout_s}
        for method, event_url in self.events:
            on_request(method, event_url)
        if self.fail is not None:
            raise self.fail
        return self.page

    def close(self):
        self.closed = True


class _Engine:
    def __init__(self, page: PageData, events=(), fail=None):
        self.page = page
        self.events = events
        self.fail = fail
        self.created = []

    def new_session(self):
        if self.fail is not None:
            raise self.fail
        session = _Session(self.page, self.events, fail=None)
        self.created.append(session)
        return session


def _page(body: bytes = b"<html>ok</html>", *, status: int = 200,
          ctype: str = "text/html", final: str = URL) -> PageData:
    return PageData(status=status, final_url=final, content_type=ctype,
                    body=body, title="ok")


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _worker(tmp_path, engine, *, verifier=None, max_bytes=1024 * 1024,
            max_zip_members=64, max_zip_uncompressed_bytes=4 * 1024 * 1024):
    ledger_path = tmp_path / "egress.jsonl"
    guard = DestinationGuard(
        _Policy(), EgressLedger(ledger_path, clock=lambda: 100.0),
        dns=lambda host: ["93.184.216.34"], dns_timeout_s=None,
    )
    pool = BrowserPool(engine, size=1)
    worker = BrowserWorker(
        guard, pool, verifier if verifier is not None else _Verifier(),
        max_bytes=max_bytes, timeout_s=5.0, max_zip_members=max_zip_members,
        max_zip_uncompressed_bytes=max_zip_uncompressed_bytes,
    )
    return worker, ledger_path, pool


def test_happy_path_qatum_then_page_and_result_row(tmp_path):
    engine = _Engine(_page(), events=[("GET", URL)])
    verifier = _Verifier()
    worker, ledger_path, _ = _worker(tmp_path, engine, verifier=verifier)
    result = worker.fetch("ep-1", URL, "qatum-token", request_id="r1")
    assert result.status == 200 and result.origin == "https://example.com"
    assert result.body == b"<html>ok</html>"
    assert result.truncated is False
    assert result.untrusted.kind == "html"
    assert verifier.calls == [("qatum-token", {
        "epishu_id": "ep-1", "method": "GET",
        "origin": "https://example.com", "path": "/page",
    })]
    assert len(engine.created) == 1
    assert engine.created[0].context == ("ep-1", "r1")
    rows = _rows(ledger_path)
    assert any(row["reason"] == "browser:request:admitted" for row in rows)
    assert any(row["reason"] == "result:200" and row["bytes"] == len(b"<html>ok</html>") for row in rows)


def test_qatum_required_before_starting_browser(tmp_path):
    engine = _Engine(_page(), events=[("GET", URL)])
    worker, ledger_path, _ = _worker(tmp_path, engine)
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "", request_id="r2")
    assert ei.value.code == "qatum_required"
    assert engine.created == []
    rows = _rows(ledger_path)
    assert rows and rows[0]["decision"] == "deny"
    assert rows[0]["reason"].startswith("result:qatum_required")


def test_qatum_denied_before_starting_browser(tmp_path):
    engine = _Engine(_page(), events=[("GET", URL)])
    worker, _, _ = _worker(tmp_path, engine, verifier=_Verifier("bad_scope"))
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "token", request_id="r3")
    assert ei.value.code == "qatum_denied" and ei.value.detail == "bad_scope"
    assert engine.created == []


def test_forbidden_main_origin_denied_and_logged(tmp_path):
    engine = _Engine(_page(), events=[("GET", URL)])
    worker, ledger_path, _ = _worker(tmp_path, engine)
    worker.guard.policy.allowed = {"https://other.example"}
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "token", request_id="r4")
    assert ei.value.code == "forbidden_origin"
    assert engine.created and engine.created[0].closed is True
    rows = _rows(ledger_path)
    assert any(row["decision"] == "deny" and row["origin"] == "https://example.com"
               and row["reason"] == "forbidden:not_allowed" for row in rows)


def test_forbidden_subresource_blocked_by_on_request(tmp_path):
    sub = "https://evil.example/tracker.js"
    engine = _Engine(_page(), events=[("GET", URL), ("GET", sub)])
    worker, ledger_path, _ = _worker(tmp_path, engine)
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "token", request_id="r5")
    assert ei.value.code == "forbidden_origin"
    rows = _rows(ledger_path)
    assert any(row["origin"] == "https://evil.example" and row["decision"] == "deny"
               for row in rows)


def test_post_subresource_denied_as_read_only(tmp_path):
    engine = _Engine(_page(), events=[("GET", URL),
                                      ("POST", "https://example.com/api")])
    worker, _, _ = _worker(tmp_path, engine)
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "token", request_id="r6")
    assert ei.value.code == "read_only"


def test_post_main_denied_as_read_only_before_browser(tmp_path):
    engine = _Engine(_page(), events=[("GET", URL)])
    worker, _, _ = _worker(tmp_path, engine)
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "token", request_id="r7", method="POST")
    assert ei.value.code == "read_only"
    assert engine.created == []


def test_query_in_main_url_rejected(tmp_path):
    engine = _Engine(_page(), events=[("GET", URL)])
    worker, _, _ = _worker(tmp_path, engine)
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL + "?q=1", "token", request_id="r8")
    assert ei.value.code == "bad_url" and ei.value.detail == "query_forbidden"
    assert engine.created == []


def test_captcha_returns_captcha_required(tmp_path):
    html = b"<html><body><div class='g-recaptcha'></div></body></html>"
    engine = _Engine(_page(html), events=[("GET", URL)])
    worker, ledger_path, _ = _worker(tmp_path, engine)
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "token", request_id="r9")
    assert ei.value.code == "captcha_required"
    rows = _rows(ledger_path)
    assert any(row["reason"] == "result:captcha_required" and row["decision"] == "deny"
               for row in rows)


def test_size_cap_truncates_body(tmp_path):
    engine = _Engine(_page(b"0123456789ABCDEF"), events=[("GET", URL)])
    worker, _, _ = _worker(tmp_path, engine, max_bytes=8)
    # 8 байт — предел и для контента, и для результата.
    result = worker.fetch("ep-1", URL, "token", request_id="r10")
    assert result.body == b"01234567"
    assert result.truncated is True


def test_zip_with_too_many_members_rejected(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("a.txt", b"a")
        archive.writestr("b.txt", b"b")
    engine = _Engine(_page(buf.getvalue(), ctype="application/zip"),
                     events=[("GET", URL)])
    worker, ledger_path, _ = _worker(tmp_path, engine, max_zip_members=1)
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "token", request_id="r11")
    assert ei.value.code == "untrusted_content"
    assert any(row["reason"] == "result:untrusted_content"
               for row in _rows(ledger_path))


def test_zip_result_carries_bounded_metadata(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("a.txt", b"a")
        archive.writestr("b.txt", b"b")
    engine = _Engine(_page(buf.getvalue(), ctype="application/zip"),
                     events=[("GET", URL)])
    worker, _, _ = _worker(tmp_path, engine)
    result = worker.fetch("ep-1", URL, "token", request_id="r12")
    assert result.untrusted.kind == "zip"
    assert result.untrusted.entries == ("a.txt", "b.txt")


def test_pdf_result_is_marked_untrusted(tmp_path):
    engine = _Engine(_page(b"%PDF-1.7\nbody", ctype="application/pdf"),
                     events=[("GET", URL)])
    worker, _, _ = _worker(tmp_path, engine)
    result = worker.fetch("ep-1", URL, "token", request_id="r13")
    assert result.untrusted.kind == "pdf"


def test_engine_start_failure_is_controlled(tmp_path):
    engine = _Engine(_page(), events=[("GET", URL)], fail=RuntimeError("no browser"))
    worker, _, _ = _worker(tmp_path, engine)
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "token", request_id="r14")
    assert ei.value.code == "browser_unavailable"


def test_engine_fetch_failure_is_browser_failed_and_session_closed(tmp_path):
    engine = _Engine(_page(), events=[("GET", URL)])
    worker, _, _ = _worker(tmp_path, engine)
    original = engine.new_session

    def new_session():
        session = original()
        session.fail = RuntimeError("renderer crashed")
        return session

    engine.new_session = new_session  # type: ignore[method-assign]
    with pytest.raises(BrowserError) as ei:
        worker.fetch("ep-1", URL, "token", request_id="r15")
    assert ei.value.code == "browser_failed"
    assert engine.created[0].closed is True
