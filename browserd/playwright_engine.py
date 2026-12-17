"""Опциональный движок Playwright для browserd (G22-R2, #390).

Playwright — runtime-зависимость только для реального браузера: модуль
импортируется лениво, поэтому ядро/CI без playwright работают. Движок
поднимает Firefox (по умолчанию) с ``--proxy-server`` на локальный
CONNECT-прокси browserd; HTTPS-трафик не расшифровывается, а каждое
соединение проверяет guard.

Перед каждым сетевым запросом страницы вызывается ``on_request``: POST/PUT
и запрещённые origin прерываются ещё в браузере. Это дополнительный слой
к прокси, а не замена ему.
"""

from __future__ import annotations

import threading

from .engine import PageData
from .errors import BrowserError
from .proxy import BrowserProxy


def _default_playwright_factory():
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001 - нет опциональной зависимости
        raise BrowserError("browser_unavailable", "playwright is not installed",
                           http_status=503) from exc
    return sync_playwright().start()


class _PlaywrightSession:
    def __init__(self, browser, playwright, proxy: BrowserProxy) -> None:
        self._browser = browser
        self._playwright = playwright
        self._proxy = proxy
        self._thread = threading.get_ident()
        self._closed = False

    def set_context(self, epishu_id: str, request_id: str) -> None:
        self._proxy.set_context(epishu_id, request_id)

    def _new_page(self):
        context = self._browser.new_context(accept_downloads=False)
        page = context.new_page()
        return context, page

    def fetch(self, url: str, *, on_request, max_bytes: int,
              timeout_s: float) -> PageData:
        if self._closed:
            raise BrowserError("browser_unavailable", "session is closed",
                               http_status=503)
        if threading.get_ident() != self._thread:
            raise BrowserError("browser_unavailable", "session thread affinity",
                               http_status=503)
        denied: list[BrowserError] = []
        context = page = None
        try:
            context, page = self._new_page()

            def handle(route, request):
                try:
                    on_request(request.method, request.url)
                except BrowserError as exc:
                    denied.append(exc)
                    route.abort()
                except Exception as exc:  # noqa: BLE001 - неизвестный отказ
                    denied.append(BrowserError("read_only", type(exc).__name__))
                    route.abort()
                else:
                    route.continue_()

            page.route("**/*", handle)
            if callable(getattr(page, "route_web_socket", None)):
                def handle_ws(ws):
                    try:
                        on_request("GET", ws.url)
                    except Exception:  # noqa: BLE001 - wss в v1 запрещён
                        pass
                    try:
                        ws.close()
                    except Exception:  # noqa: BLE001
                        pass

                try:
                    page.route_web_socket("**/*", handle_ws)
                except Exception:  # noqa: BLE001 - версия без WS-роутинга
                    pass
            timeout_ms = max(1, int(timeout_s * 1000))
            try:
                response = page.goto(url, wait_until="domcontentloaded",
                                     timeout=timeout_ms)
            except Exception as exc:  # noqa: BLE001
                if denied:
                    raise denied[0] from exc
                raise BrowserError("browser_failed", type(exc).__name__,
                                   http_status=502) from exc
            try:
                page.wait_for_load_state("networkidle",
                                         timeout=min(3000, timeout_ms))
            except Exception:  # noqa: BLE001 - долгие поллинги не фатальны
                pass
            if denied:
                raise denied[0]
            raw = page.content().encode("utf-8", "replace")
            content_type = ""
            try:
                content_type = response.headers.get("content-type", "") or ""
            except Exception:  # noqa: BLE001
                content_type = ""
            status = int(getattr(response, "status", 0) or 0)
            return PageData(
                status=status,
                final_url=page.url,
                content_type=content_type,
                body=raw[:max_bytes + 1],
                title=page.title(),
            )
        finally:
            for closer in (
                getattr(page, "close", None),
                getattr(context, "close", None),
            ):
                if callable(closer):
                    try:
                        closer()
                    except Exception:  # noqa: BLE001
                        pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for closer in (
            getattr(self._browser, "close", None),
            getattr(self._playwright, "stop", None),
            self._proxy.stop,
        ):
            if callable(closer):
                try:
                    closer()
                except Exception:  # noqa: BLE001
                    pass


class PlaywrightEngine:
    """Создаёт независимые browser-сессии с собственным CONNECT-прокси."""

    def __init__(self, guard, *, browser: str = "firefox", headless: bool = True,
                 playwright_factory=None, proxy_factory=BrowserProxy) -> None:
        if browser not in ("firefox", "chromium"):
            raise ValueError("browser must be 'firefox' or 'chromium'")
        self.guard = guard
        self.browser = browser
        self.headless = headless
        self._factory = playwright_factory or _default_playwright_factory
        self._proxy_factory = proxy_factory

    def new_session(self) -> _PlaywrightSession:
        proxy = self._proxy_factory(self.guard)
        proxy.start()
        playwright = None
        try:
            playwright = self._factory()
            browser_type = getattr(playwright, self.browser)
            browser = browser_type.launch(
                headless=self.headless,
                proxy={"server": proxy.url, "bypass": ""},
            )
        except Exception as exc:
            try:
                if playwright is not None:
                    playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            proxy.stop()
            if isinstance(exc, BrowserError):
                raise
            raise BrowserError("browser_unavailable", type(exc).__name__,
                               http_status=503) from exc
        return _PlaywrightSession(browser, playwright, proxy)
