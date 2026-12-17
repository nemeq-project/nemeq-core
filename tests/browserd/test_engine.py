"""G22-R2: Playwright-адаптер (fake-Playwright, без установленного браузера)."""

from __future__ import annotations

import re

import pytest

from browserd.errors import BrowserError
from browserd.guard import DestinationGuard
from browserd.playwright_engine import PlaywrightEngine
from egress.ledger import EgressLedger
from egress.policy import Decision


class _Policy:
    def __init__(self, allowed=("https://example.com",)):
        self.allowed = set(allowed)

    def authorize(self, epishu_id, origin, method):
        if origin in self.allowed and method == "GET":
            return Decision(True, "allowed", "web:example.com", 1)
        return Decision(False, "not_allowed", version=1)

    def assigned_group(self, epishu_id):
        return "web"


class _Request:
    def __init__(self, method, url):
        self.method = method
        self.url = url


class _Route:
    def __init__(self):
        self.aborted = False
        self.continued = False

    def abort(self):
        self.aborted = True

    def continue_(self):
        self.continued = True


class _WebSocketRoute:
    def __init__(self, url):
        self.url = url
        self.closed = False

    def close(self):
        self.closed = True


class _Response:
    status = 200
    headers = {"content-type": "text/html"}


class _Page:
    def __init__(self, content="hello world", requests=(), websockets=()):
        self._content = content
        self._requests = list(requests)
        self._websockets = list(websockets)
        self.handler = None
        self.ws_handler = None
        self.ws_seen = []
        self.url = "about:blank"
        self.closed = False
        self.routes = []

    def route(self, pattern, handler):
        self.handler = handler

    def route_web_socket(self, pattern, handler):
        self.ws_handler = handler

    def _dispatch(self, method, url):
        route = _Route()
        self.routes.append((method, url, route))
        self.handler(route, _Request(method, url))

    def goto(self, url, *, wait_until, timeout):
        self.url = url
        self._dispatch("GET", url)
        for method, extra_url in self._requests:
            self._dispatch(method, extra_url)
        for ws_url in self._websockets:
            ws = _WebSocketRoute(ws_url)
            self.ws_seen.append(ws)
            self.ws_handler(ws)
        return _Response()

    def wait_for_load_state(self, state, timeout=None):
        return None

    def content(self):
        return self._content

    def title(self):
        return "Example"

    def close(self):
        self.closed = True


class _Context:
    def __init__(self, page):
        self.page = page
        self.closed = False

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


class _Browser:
    def __init__(self, page):
        self.page = page
        self.context_options = None
        self.closed = False

    def new_context(self, **kwargs):
        self.context_options = kwargs
        return _Context(self.page)

    def close(self):
        self.closed = True


class _BrowserType:
    def __init__(self, browser):
        self.browser = browser
        self.launch_kwargs = None

    def launch(self, **kwargs):
        self.launch_kwargs = kwargs
        return self.browser


class _Playwright:
    def __init__(self, browser):
        self.firefox = _BrowserType(browser)
        self.stopped = False

    def stop(self):
        self.stopped = True


def _guard(tmp_path, policy=None):
    ledger_path = tmp_path / "egress.jsonl"
    guard = DestinationGuard(
        policy or _Policy(), EgressLedger(ledger_path),
        dns=lambda host: ["93.184.216.34"], dns_timeout_s=None,
    )
    return guard, ledger_path


def test_engine_launches_firefox_with_local_proxy(tmp_path):
    page = _Page("hello world")
    browser = _Browser(page)
    playwright = _Playwright(browser)
    guard, _ = _guard(tmp_path)
    engine = PlaywrightEngine(guard, playwright_factory=lambda: playwright)
    session = engine.new_session()
    launch = playwright.firefox.launch_kwargs
    assert launch is not None and launch["headless"] is True
    assert re.match(r"^http://127\.0\.0\.1:\d+$", launch["proxy"]["server"])
    assert launch["proxy"]["bypass"] == ""
    session.set_context("ep-1", "r1")
    page._content = "hello world"
    seen = []
    result = session.fetch(
        "https://example.com/page",
        on_request=lambda method, url: seen.append((method, url)),
        max_bytes=5, timeout_s=1.0,
    )
    assert seen == [("GET", "https://example.com/page")]
    assert result.status == 200 and result.final_url == "https://example.com/page"
    assert result.content_type == "text/html"
    assert result.body == b"hello "  # max_bytes + 1 для корректного truncated
    assert result.title == "Example"
    assert page.routes[0][2].continued is True
    session.close()
    assert browser.closed is True and playwright.stopped is True and page.closed is True


def test_read_only_post_request_is_aborted(tmp_path):
    page = _Page("ok", requests=[("POST", "https://example.com/api")])
    browser = _Browser(page)
    guard, _ = _guard(tmp_path)
    session = PlaywrightEngine(
        guard, playwright_factory=lambda: _Playwright(browser),
    ).new_session()

    def on_request(method, url):
        if method not in ("GET", "HEAD"):
            raise BrowserError("read_only", method)

    with pytest.raises(BrowserError) as ei:
        session.fetch("https://example.com/", on_request=on_request,
                      max_bytes=1024, timeout_s=1.0)
    assert ei.value.code == "read_only"
    post_route = [route for method, _, route in page.routes if method == "POST"][0]
    assert post_route.aborted is True
    session.close()


def test_forbidden_subresource_is_aborted_by_policy(tmp_path):
    page = _Page("ok", requests=[("GET", "https://evil.example/x.js")])
    browser = _Browser(page)
    guard, ledger_path = _guard(tmp_path)
    session = PlaywrightEngine(
        guard, playwright_factory=lambda: _Playwright(browser),
    ).new_session()

    def on_request(method, url):
        guard.check_url("ep-1", "r2", url, method=method, record=True)

    with pytest.raises(BrowserError) as ei:
        session.fetch("https://example.com/", on_request=on_request,
                      max_bytes=1024, timeout_s=1.0)
    assert ei.value.code == "forbidden_origin"
    evil_route = [route for method, url, route in page.routes
                  if url == "https://evil.example/x.js"][0]
    assert evil_route.aborted is True
    assert '"origin":"https://evil.example"' in ledger_path.read_text()
    session.close()


def test_websocket_is_closed_and_logged_by_v1_policy(tmp_path):
    page = _Page("ok", websockets=["wss://example.com/socket"])
    browser = _Browser(page)
    guard, _ = _guard(tmp_path)
    session = PlaywrightEngine(
        guard, playwright_factory=lambda: _Playwright(browser),
    ).new_session()
    seen = []

    def on_request(method, url):
        seen.append((method, url))
        guard.check_url("ep-1", "r-ws", url, method=method, record=True)

    result = session.fetch("https://example.com/", on_request=on_request,
                           max_bytes=1024, timeout_s=1.0)
    assert result.status == 200
    assert ("GET", "wss://example.com/socket") in seen
    assert page.ws_seen[0].closed is True
    session.close()


def test_launch_failure_stops_proxy(tmp_path):
    class _BadPlaywright:
        def __init__(self):
            self.firefox = self

        def launch(self, **kwargs):
            raise RuntimeError("no browser binary")

        def stop(self):
            raise AssertionError("stop must not be called when start failed")

    stopped = []

    class _Proxy:
        url = "http://127.0.0.1:1"

        def start(self):
            return self

        def stop(self):
            stopped.append(True)

    guard, _ = _guard(tmp_path)
    engine = PlaywrightEngine(guard, playwright_factory=lambda: _BadPlaywright(),
                              proxy_factory=lambda g: _Proxy())
    with pytest.raises(BrowserError) as ei:
        engine.new_session()
    assert ei.value.code == "browser_unavailable"
    assert stopped == [True]


def test_start_failure_stops_playwright_and_proxy(tmp_path):
    stopped = []

    class _FailingFactory:
        def __call__(self):
            raise RuntimeError("playwright import failed")

    class _Proxy:
        url = "http://127.0.0.1:2"

        def start(self):
            return self

        def stop(self):
            stopped.append(True)

    guard, _ = _guard(tmp_path)
    engine = PlaywrightEngine(guard, playwright_factory=_FailingFactory(),
                              proxy_factory=lambda g: _Proxy())
    with pytest.raises(BrowserError) as ei:
        engine.new_session()
    assert ei.value.code == "browser_unavailable"
    assert stopped == [True]
