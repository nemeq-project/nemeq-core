"""nqctl Epishu snapshot pagination: empty next-token is the only proof."""

from __future__ import annotations

import pytest

from nqctl.cli import _all_epishus


class FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def list(self, plural, limit=None, continue_token=None):
        self.calls.append((plural, limit, continue_token))
        for token, page in self.pages:
            if token == continue_token:
                return page
        raise AssertionError(f"unexpected token {continue_token!r}")


def page(items, next_token):
    return {"items": items, "metadata": {"continue": next_token or ""}}


def test_reads_all_pages() -> None:
    client = FakeClient([
        (None, page([{"metadata": {"name": "a"}}], "2")),
        ("2", page([{"metadata": {"name": "b"}}], None)),
    ])
    assert [item["metadata"]["name"] for item in _all_epishus(client)] == ["a", "b"]
    assert [call[2] for call in client.calls] == [None, "2"]


def test_missing_metadata_is_not_complete() -> None:
    client = FakeClient([(None, {"items": []})])
    with pytest.raises(RuntimeError):
        _all_epishus(client)


def test_pagination_loop_rejected() -> None:
    client = FakeClient([
        (None, page([], "2")),
        ("2", page([], "2")),
    ])
    with pytest.raises(RuntimeError):
        _all_epishus(client)
