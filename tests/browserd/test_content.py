"""G22-R2: size-cap, captcha-граница и недоверенные PDF/zip."""

from __future__ import annotations

import io
import zipfile

import pytest

from browserd.content import (
    cap_body,
    detect_captcha,
    inspect_untrusted,
)
from browserd.errors import BrowserError


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buf.getvalue()


def test_cap_body_truncates_and_validates_limit():
    body, truncated = cap_body(b"0123456789", 10)
    assert body == b"0123456789" and truncated is False
    body, truncated = cap_body(b"0123456789", 4)
    assert body == b"0123" and truncated is True
    for bad in (0, -1, True, "8"):
        with pytest.raises(BrowserError) as ei:
            cap_body(b"x", bad)  # type: ignore[arg-type]
        assert ei.value.code == "bad_limit"


@pytest.mark.parametrize("html", [
    b"<html><body><div class='g-recaptcha' data-sitekey='x'></div></body></html>",
    b"<html><head><title>Just a moment...</title></head></html>",
    b"<html><body>hcaptcha.com widget</body></html>",
    b"<html><body>cf-turnstile</body></html>",
    "<html><body>Я не робот</body></html>".encode("utf-8"),
])
def test_captcha_markers_detected(html):
    assert detect_captcha(html, 200) is True


def test_captcha_title_and_status_boundary():
    assert detect_captcha(b"<title>Captcha</title>", 200) is True
    assert detect_captcha(b"<title>Sign in</title> captcha", 429) is True
    assert detect_captcha(b"", 200) is False
    assert detect_captcha(b"<title>Normal page</title><p>captcha</p>", 200) is False


def test_untrusted_pdf_requires_header_and_size_cap():
    info = inspect_untrusted(b"%PDF-1.7\n...", "application/pdf")
    assert info.kind == "pdf" and info.size == 12
    with pytest.raises(BrowserError) as ei:
        inspect_untrusted(b"not a pdf", "application/pdf")
    assert ei.value.code == "untrusted_content"
    with pytest.raises(BrowserError) as ei:
        inspect_untrusted(b"%PDF-1.7" + b"x" * 20, "application/pdf", max_bytes=10)
    assert ei.value.code == "size_limit"


def test_zip_lists_entries_and_rejects_bad_archives():
    data = _zip({"a.txt": b"one", "dir/b.txt": b"two"})
    info = inspect_untrusted(data, "application/zip")
    assert info.kind == "zip"
    assert info.entries == ("a.txt", "dir/b.txt")
    with pytest.raises(BrowserError) as ei:
        inspect_untrusted(b"PK\x03\x04broken", "application/zip")
    assert ei.value.code == "untrusted_content"


def test_zip_limits_members_uncompressed_and_traversal():
    data = _zip({"a.txt": b"one", "b.txt": b"two"})
    with pytest.raises(BrowserError) as ei:
        inspect_untrusted(data, "application/zip", max_zip_members=1)
    assert ei.value.code == "untrusted_content"
    with pytest.raises(BrowserError) as ei:
        inspect_untrusted(data, "application/zip", max_zip_uncompressed_bytes=3)
    assert ei.value.code == "size_limit"
    traversal = _zip({"../evil.txt": b"x"})
    with pytest.raises(BrowserError) as ei:
        inspect_untrusted(traversal, "application/zip")
    assert ei.value.code == "untrusted_content"
    absolute = _zip({"/etc/passwd": b"x"})
    with pytest.raises(BrowserError) as ei:
        inspect_untrusted(absolute, "application/zip")
    assert ei.value.code == "untrusted_content"


def test_zip_symlink_entry_rejected():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777 << 16)
        archive.writestr(info, b"target")
    with pytest.raises(BrowserError) as ei:
        inspect_untrusted(buf.getvalue(), "application/zip")
    assert ei.value.code == "untrusted_content"


def test_html_and_other_are_not_executed():
    assert inspect_untrusted(b"<html></html>", "text/html").kind == "html"
    assert inspect_untrusted(b"plain text", "text/plain").kind == "other"
    # TeX не запускается: это просто байты.
    info = inspect_untrusted(br"\documentclass{article}", "text/x-tex")
    assert info.kind == "other"
