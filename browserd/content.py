"""Размер-кап, капча и недоверенный контент (PDF/zip) для browserd.

Правила пилота:
- тело страницы скачивается не больше ``max_bytes`` (лишнее отбрасывается);
- капча распознаётся по виджетам/заголовку и возвращается как
  ``captcha_required`` — граница, не обходим;
- PDF/zip — недоверенный ввод: только проверка заголовка/центрального
  каталога и лимиты, без распаковки-исполнения и без запуска TeX.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath

from .errors import BrowserError

DEFAULT_MAX_BYTES = 1024 * 1024
DEFAULT_MAX_ZIP_MEMBERS = 64
DEFAULT_MAX_ZIP_UNCOMPRESSED = 4 * 1024 * 1024

_CAPTCHA_WIDGETS = (
    b"g-recaptcha",
    b"h-captcha",
    b"hcaptcha.com",
    b"cf-turnstile",
    b"challenges.cloudflare.com",
    b"recaptcha/api.js",
    b"captcha-widget",
    b"id=\"captcha\"",
    b"name=\"captcha\"",
)
_CAPTCHA_PHRASES = (
    "я не робот",
    "подтвердите, что вы человек",
    "i'm not a robot",
    "i am not a robot",
    "verify you are human",
    "are you human",
)
_CAPTCHA_TITLES = (
    "captcha",
    "just a moment",
    "attention required",
    "verify you are human",
    "are you human",
    "robot check",
    "проверка браузера",
    "\u043a\u0430\u043f\u0447\u0430",
)
_TITLE_RE = re.compile(rb"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_MAX_TITLE_CHARS = 256


@dataclass(frozen=True)
class UntrustedInfo:
    kind: str
    size: int
    entries: tuple[str, ...] = ()
    truncated: bool = False


def cap_body(body: bytes, max_bytes: int) -> tuple[bytes, bool]:
    if not isinstance(body, (bytes, bytearray)):
        raise BrowserError("bad_body", "body must be bytes")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise BrowserError("bad_limit", "max_bytes must be int > 0")
    raw = bytes(body)
    if len(raw) <= max_bytes:
        return raw, False
    return raw[:max_bytes], True


def _title(body: bytes) -> str:
    match = _TITLE_RE.search(body)
    if not match:
        return ""
    raw = match.group(1)[:2048]
    try:
        text = raw.decode("utf-8", "replace")
    except Exception:  # pragma: no cover - decode with replace не бросает
        text = ""
    return " ".join(text.split())[:_MAX_TITLE_CHARS].lower()


def detect_captcha(body: bytes, status: int = 200) -> bool:
    """True, если страница выглядит как captcha-барьер (не обходим)."""
    if not body:
        return False
    lowered = body.lower()
    if any(marker in lowered for marker in _CAPTCHA_WIDGETS):
        return True
    text = body.decode("utf-8", "ignore").lower()
    if any(marker in text for marker in _CAPTCHA_PHRASES):
        return True
    title = _title(body)
    if title and any(marker in title for marker in _CAPTCHA_TITLES):
        return True
    # 403/429 с явным captcha в видимом тексте — тоже граница, не обход.
    if status in (403, 429) and (b"captcha" in lowered or b"robot" in lowered
                                 or "капча" in text):
        return True
    return False


def _zip_info(body: bytes, *, max_members: int,
              max_uncompressed: int) -> tuple[str, ...]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise BrowserError("untrusted_content", "bad zip") from exc
    names: list[str] = []
    total = 0
    with archive:
        infos = archive.infolist()
        if len(infos) > max_members:
            raise BrowserError("untrusted_content", "too many zip members")
        for info in infos:
            name = info.filename
            if not name or "\x00" in name or "\\" in name:
                raise BrowserError("untrusted_content", "unsafe zip name")
            pure = PurePosixPath(name)
            if pure.is_absolute() or ".." in pure.parts:
                raise BrowserError("untrusted_content", "zip path traversal")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise BrowserError("untrusted_content", "zip symlink")
            if info.flag_bits & 0x1:
                raise BrowserError("untrusted_content", "encrypted zip")
            total += max(0, int(info.file_size))
            if total > max_uncompressed:
                raise BrowserError("size_limit", "zip uncompressed limit")
            names.append(name)
    return tuple(names)


def inspect_untrusted(
    body: bytes,
    content_type: str = "",
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_zip_members: int = DEFAULT_MAX_ZIP_MEMBERS,
    max_zip_uncompressed_bytes: int = DEFAULT_MAX_ZIP_UNCOMPRESSED,
) -> UntrustedInfo:
    """Распознать и ограничить PDF/zip; HTML и прочее — ``other``."""
    if not isinstance(body, (bytes, bytearray)):
        raise BrowserError("bad_body", "body must be bytes")
    raw = bytes(body)
    if len(raw) > max_bytes:
        raise BrowserError("size_limit", "body exceeds max_bytes")
    ctype = (content_type or "").lower()
    if "application/pdf" in ctype or raw.startswith(b"%PDF-"):
        if not raw.startswith(b"%PDF-"):
            raise BrowserError("untrusted_content", "bad pdf header")
        return UntrustedInfo("pdf", len(raw))
    if "zip" in ctype or raw.startswith(b"PK\x03\x04"):
        names = _zip_info(raw, max_members=max_zip_members,
                          max_uncompressed=max_zip_uncompressed_bytes)
        return UntrustedInfo("zip", len(raw), entries=names)
    if "html" in ctype or raw.lstrip().startswith(b"<"):
        return UntrustedInfo("html", len(raw))
    return UntrustedInfo("other", len(raw))
