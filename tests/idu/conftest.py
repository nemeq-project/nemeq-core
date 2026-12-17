"""Общие фикстуры: fake-транспорт и собранный gateway без сети."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from idu.audit import AuditLog  # noqa: E402
from idu.authz import StaticAuthorizer  # noqa: E402
from idu.config import GatewayConfig, ProviderConfig, Secret  # noqa: E402
from idu.gateway import Gateway  # noqa: E402
from idu.metrics import Metrics  # noqa: E402
from idu.quota import Quota, QuotaStore  # noqa: E402


class FakeTransport:
    def __init__(self, status: int = 200, body: dict | None = None, exc: Exception | None = None):
        self.status = status
        self.body = body if body is not None else ok_body()
        self.exc = exc
        self.calls: list[dict] = []

    def post_json(self, url, headers, payload, timeout):
        self.calls.append(
            {"url": url, "headers": headers, "payload": payload, "timeout": timeout}
        )
        if self.exc is not None:
            raise self.exc
        return self.status, self.body


def ok_body(text: str = "привет", prompt: int = 10, completion: int = 5) -> dict:
    return {
        "id": "chatcmpl-1",
        "model": "deepseek/deepseek-v4.1-flash",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    }


@pytest.fixture
def cfg(tmp_path):
    provider = ProviderConfig(
        name="routerai",
        base_url="https://routerai.example/api/v1",
        api_key=Secret("sk-test-SECRET-123"),
        timeout_s=30.0,
        price_input_per_mtok=30.0,
        price_output_per_mtok=120.0,
    )
    return GatewayConfig(
        providers={"routerai": provider},
        default_timeout_s=30.0,
        audit_path=tmp_path / "audit.jsonl",
        ledger_path=tmp_path / "ledger.jsonl",
        hisabu_path=tmp_path / "hisabu.sqlite",
    )


@pytest.fixture
def gateway(cfg):
    transport = FakeTransport()
    quota = QuotaStore(
        cfg.hisabu_path,
        {"vera": Quota(max_tokens_per_day=10_000, max_requests_per_day=100)},
        clock=lambda: 1_800_000_000.0,
    )
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        quota=quota,
        audit=AuditLog(cfg.audit_path, clock=lambda: 1_800_000_000.0),
        metrics=Metrics(),
        clock=lambda: 1_800_000_000.0,
    )
    gw.transport = transport  # type: ignore[assignment]
    return gw


def read_jsonl(path):
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


def read_ledger(db_path):
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM ledger ORDER BY seq"
        )]
    finally:
        connection.close()


def read_reservations(db_path):
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM reservations ORDER BY created_at, reservation_id"
        )]
    finally:
        connection.close()
