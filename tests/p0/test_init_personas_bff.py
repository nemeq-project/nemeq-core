"""Tests for nqctl init-personas via BFF (core #98).

Tests:
1. cmd_init_personas creates epishus via BFF and sets Ready status
2. Idempotent: 409 skip for existing personas
3. ApiError on create failure propagates
4. ApiError on status update propagates
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from nqctl.client import ApiError, Client
from nqctl.commands import cmd_init_personas


class MockClient:
    """Light mock for Client with BFF methods."""

    def __init__(self, create_responses: dict | None = None, list_responses: dict | None = None):
        self.calls: list[tuple[str, dict]] = []
        self._create_responses = create_responses or {}
        self._list_responses = list_responses or {}

    def bff_create_epishu(self, epishu: str, spec: dict) -> dict:
        self.calls.append(("bff_create_epishu", {"epishu": epishu, "spec": spec}))
        resp = self._create_responses.get(epishu)
        if isinstance(resp, dict) and resp.get("_exc"):
            raise resp["_exc"]
        if isinstance(resp, dict) and resp.get("_409"):
            raise ApiError(409, {"title": "Conflict", "detail": f"epishu {epishu} exists"})
        return {"ok": True, "id": epishu, "state": "Running", "status": "Created"}

    def bff_update_status(self, name: str, state: str) -> dict:
        self.calls.append(("bff_update_status", {"name": name, "state": state}))
        resp = self._create_responses.get(f"status/{name}")
        if isinstance(resp, dict) and resp.get("_exc"):
            raise resp["_exc"]
        return {"ok": True, "id": name, "state": state}

    def list(self, plural: str) -> dict:
        resp = self._list_responses.get(plural, {})
        return resp


class TestInitPersonasCreate:
    """cmd_init_personas creates epishus via BFF and sets Ready."""

    def test_creates_three_personas(self):
        client = MockClient()
        code, out = cmd_init_personas(client)
        assert code == 0
        result = json.loads(out)
        assert result["ok"] is True
        names = {r["epishu"] for r in result["personas"]}
        assert names == {"octavia", "lira", "ada"}

    def test_each_phase_ready(self):
        client = MockClient()
        code, out = cmd_init_personas(client)
        result = json.loads(out)
        for persona in result["personas"]:
            assert persona["phase"] == "Ready"
            assert persona["status_code"] == 200

    def test_bff_calls_order(self):
        client = MockClient()
        cmd_init_personas(client)
        # Should be: create octavia, create lira, create ada,
        # then status octavia, status lira, status ada
        create_calls = [c for c in client.calls if c[0] == "bff_create_epishu"]
        status_calls = [c for c in client.calls if c[0] == "bff_update_status"]
        assert len(create_calls) == 3
        assert len(status_calls) == 3
        create_names = [c[1]["epishu"] for c in create_calls]
        assert create_names == ["octavia", "lira", "ada"]
        status_names = [c[1]["name"] for c in status_calls]
        assert status_names == ["octavia", "lira", "ada"]
        for c in status_calls:
            assert c[1]["state"] == "Ready"

    def test_spec_kind_awilu(self):
        client = MockClient()
        cmd_init_personas(client)
        for call in client.calls:
            if call[0] == "bff_create_epishu":
                assert call[1]["spec"]["kind"] == "awilu"
                assert call[1]["spec"]["readOnly"] is True


class TestInitPersonasIdempotent:
    """Idempotent: 409 skip for existing personas."""

    def test_409_skip_all_exists(self):
        client = MockClient(
            create_responses={
                "octavia": {"_409": True},
                "lira": {"_409": True},
                "ada": {"_409": True},
            },
            list_responses={
                "epishus": {
                    "items": [
                        {"metadata": {"name": "octavia"}, "status": {"phase": "Ready"}},
                        {"metadata": {"name": "lira"}, "status": {"phase": "Ready"}},
                        {"metadata": {"name": "ada"}, "status": {"phase": "Ready"}},
                    ]
                }
            },
        )
        code, out = cmd_init_personas(client)
        assert code == 0
        result = json.loads(out)
        for persona in result["personas"]:
            assert persona.get("idempotent") is True
            assert persona["phase"] == "Ready"
            assert persona["status_code"] == 200

    def test_409_skip_partial(self):
        client = MockClient(
            create_responses={
                "octavia": {"_409": True},
                "lira": {"_409": True},
                "ada": {},
            },
            list_responses={
                "epishus": {
                    "items": [
                        {"metadata": {"name": "octavia"}, "status": {"phase": "Ready"}},
                        {"metadata": {"name": "lira"}, "status": {"phase": "Ready"}},
                    ]
                }
            },
        )
        code, out = cmd_init_personas(client)
        assert code == 0
        result = json.loads(out)
        ada = [p for p in result["personas"] if p["epishu"] == "ada"][0]
        assert ada["phase"] == "Ready"
        assert ada["status_code"] == 200
        assert ada.get("idempotent") is not True


class TestInitPersonasErrors:
    """ApiError propagation."""

    def test_create_failure_returns_error(self):
        client = MockClient(
            create_responses={
                "octavia": {"_exc": ApiError(500, {"title": "Server Error"})},
            },
        )
        code, out = cmd_init_personas(client)
        assert code == 500
        result = json.loads(out)
        assert result["title"] == "PersonaCreateFailed"

    def test_status_failure_returns_error(self):
        client = MockClient(
            create_responses={
                "octavia": {},
                "lira": {},
                "ada": {},
                "status/lira": {"_exc": ApiError(500, {"title": "Server Error"})},
            },
        )
        code, out = cmd_init_personas(client)
        assert code == 500
        result = json.loads(out)
        assert result["title"] == "PersonaStatusFailed"
        assert result["epishu"] == "lira"
