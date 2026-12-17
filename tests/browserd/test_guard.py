"""G22-R2: SSRF/allowlist guard browser_fetch (без сети)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from browserd.errors import BrowserError
from browserd.guard import DestinationGuard
from egress.ledger import EgressLedger, LedgerError
from egress.policy import Decision, PolicyStore


class _Policy:
    def __init__(self, allowed=("https://example.com",), version=7,
                 group="web"):
        self.allowed = set(allowed)
        self.version = version
        self.group = group
        self.calls = []

    def authorize(self, epishu_id, origin, method):
        self.calls.append((epishu_id, origin, method))
        if origin in self.allowed and method in ("GET", "HEAD"):
            return Decision(True, "allowed", "web:example.com", self.version)
        return Decision(False, "not_allowed", version=self.version)

    def assigned_group(self, epishu_id):
        return self.group


class _FailingLedger:
    path = Path("/dev/null")

    def append(self, **fields):
        raise LedgerError("ledger_unavailable", "disk")


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _guard(tmp_path, *, policy=None, dns=None, extra_deny=()):
    ledger_path = tmp_path / "egress.jsonl"
    ledger = EgressLedger(ledger_path, clock=lambda: 100.0)
    policy = policy or _Policy()
    guard = DestinationGuard(
        policy, ledger, dns=dns or (lambda host: ["93.184.216.34"]),
        extra_deny=extra_deny, dns_timeout_s=None,
    )
    return guard, policy, ledger_path


def test_allowed_origin_public_ip_records_allow_and_hides_query(tmp_path):
    guard, policy, path = _guard(tmp_path)
    dest = guard.check_url("ep-1", "r1", "https://example.com/page?token=SECRET",
                           kind="request")
    assert dest.origin == "https://example.com"
    assert dest.ip == "93.184.216.34"
    assert dest.addresses == ("93.184.216.34",)
    assert dest.kind == "request"
    rows = _rows(path)
    assert len(rows) == 1
    assert rows[0]["decision"] == "allow"
    assert rows[0]["origin"] == "https://example.com"
    assert rows[0]["ip"] == "93.184.216.34"
    assert rows[0]["method"] == "GET"
    assert rows[0]["reason"] == "browser:request:admitted"
    assert rows[0]["policy_version"] == 7
    assert rows[0]["rule_id"] == "web:example.com"
    assert rows[0]["group"] == "web"
    assert "SECRET" not in path.read_text()
    assert policy.calls == [("ep-1", "https://example.com", "GET")]


def test_forbidden_origin_denied_before_dns(tmp_path):
    dns_calls = []
    guard, _, path = _guard(
        tmp_path, dns=lambda host: dns_calls.append(host) or ["93.184.216.34"],
    )
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r2", "https://evil.example/x")
    assert ei.value.code == "forbidden_origin"
    assert dns_calls == []
    rows = _rows(path)
    assert len(rows) == 1 and rows[0]["decision"] == "deny"
    assert rows[0]["origin"] == "https://evil.example"
    assert rows[0]["reason"] == "forbidden:not_allowed"


@pytest.mark.parametrize("ip,detail", [
    ("127.0.0.1", "loopback"),
    ("10.0.0.5", "private"),
    ("169.254.169.254", "metadata"),
    ("::1", "loopback"),
    ("::ffff:127.0.0.1", "loopback"),
    ("100.64.0.1", "reserved"),
])
def test_ssrf_after_dns_is_denied(tmp_path, ip, detail):
    guard, _, path = _guard(tmp_path, dns=lambda host: [ip])
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r3", "https://example.com/x")
    assert ei.value.code == "ssrf_denied"
    assert ei.value.detail == detail
    rows = _rows(path)
    assert len(rows) == 1
    assert rows[0]["decision"] == "deny"
    assert rows[0]["reason"] == f"ssrf:{detail}"
    assert rows[0]["ip"] == ""


def test_extra_deny_infra_cidr_is_ssrf(tmp_path):
    guard, _, path = _guard(
        tmp_path, dns=lambda host: ["93.184.216.34"],
        extra_deny=["93.184.216.0/24"],
    )
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r4", "https://example.com/x")
    assert ei.value.code == "ssrf_denied"
    assert ei.value.detail == "nemeq_infra"
    assert _rows(path)[0]["reason"] == "ssrf:nemeq_infra"


def test_mixed_public_and_private_dns_denies_whole_host(tmp_path):
    guard, _, path = _guard(
        tmp_path, dns=lambda host: ["93.184.216.34", "10.0.0.5"],
    )
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r5", "https://example.com/x")
    assert ei.value.code == "ssrf_denied"
    assert _rows(path)[0]["decision"] == "deny"


def test_dns_rebinding_a_public_then_private_denied(tmp_path):
    answers = iter([["93.184.216.34"], ["10.0.0.7"]])
    guard, _, path = _guard(tmp_path, dns=lambda host: next(answers))
    first = guard.check_origin("ep-1", "r6", "example.com")
    assert first.ip == "93.184.216.34"
    with pytest.raises(BrowserError) as ei:
        guard.check_origin("ep-1", "r6", "example.com")
    assert ei.value.code == "ssrf_denied"
    rows = _rows(path)
    assert [row["decision"] for row in rows] == ["allow", "deny"]
    assert rows[1]["reason"] == "ssrf:private"


def test_dns_rebinding_aaaa_public_then_loopback_denied(tmp_path):
    answers = iter([["93.184.216.34"], ["::1"]])
    guard, _, path = _guard(tmp_path, dns=lambda host: next(answers))
    guard.check_origin("ep-1", "r7", "example.com")
    with pytest.raises(BrowserError) as ei:
        guard.check_origin("ep-1", "r7", "example.com")
    assert ei.value.code == "ssrf_denied"
    assert ei.value.detail == "loopback"
    assert _rows(path)[1]["reason"] == "ssrf:loopback"


def test_dns_rebinding_aaaa_only_public_then_private_denied(tmp_path):
    answers = iter([["93.184.216.34"], ["::ffff:10.0.0.9"]])
    guard, _, path = _guard(tmp_path, dns=lambda host: next(answers))
    guard.check_origin("ep-1", "r8", "example.com")
    with pytest.raises(BrowserError) as ei:
        guard.check_origin("ep-1", "r8", "example.com")
    assert ei.value.code == "ssrf_denied"
    assert ei.value.detail == "private"


def test_read_only_rejects_post_before_any_dns(tmp_path):
    dns_calls = []
    guard, _, path = _guard(
        tmp_path, dns=lambda host: dns_calls.append(host) or ["93.184.216.34"],
    )
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r9", "https://example.com/x", method="POST")
    assert ei.value.code == "read_only"
    assert dns_calls == []
    assert _rows(path) == []


@pytest.mark.parametrize("url", [
    "http://example.com/",
    "https://93.184.216.34/",
    "https://user:pass@example.com/",
    "https://example.com:8443/",
    "https://localhost/",
])
def test_bad_urls_denied_and_logged(tmp_path, url):
    guard, _, path = _guard(tmp_path)
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r10", url)
    assert ei.value.code == "bad_url"
    rows = _rows(path)
    assert len(rows) == 1 and rows[0]["decision"] == "deny"
    assert rows[0]["reason"].startswith("bad_url:")


def test_query_rejected_for_main_when_requested(tmp_path):
    guard, _, path = _guard(tmp_path)
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r11", "https://example.com/?q=1",
                        allow_query=False)
    assert ei.value.code == "query_forbidden"
    assert _rows(path)[0]["decision"] == "deny"


def test_wrong_port_on_connect_denied(tmp_path):
    guard, _, path = _guard(tmp_path)
    with pytest.raises(BrowserError) as ei:
        guard.check_origin("ep-1", "r12", "example.com", port=8443)
    assert ei.value.code == "bad_port"
    assert _rows(path)[0]["reason"] == "bad_port"


def test_websocket_destination_denied_in_v1(tmp_path):
    guard, _, path = _guard(tmp_path)
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r17", "wss://example.com/socket", kind="websocket")
    assert ei.value.code == "bad_url"
    rows = _rows(path)
    assert len(rows) == 1 and rows[0]["decision"] == "deny"


def test_forbidden_redirect_origin_denied(tmp_path):
    guard, _, path = _guard(tmp_path)
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r18", "https://evil.example/next", kind="redirect")
    assert ei.value.code == "forbidden_origin"
    rows = _rows(path)
    assert rows[0]["decision"] == "deny" and rows[0]["origin"] == "https://evil.example"


def test_policy_exception_fails_closed(tmp_path):
    class _Broken(_Policy):
        def authorize(self, *args, **kwargs):
            raise RuntimeError("boom")

    guard, _, path = _guard(tmp_path, policy=_Broken())
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r13", "https://example.com/")
    assert ei.value.code == "policy_unavailable"
    assert _rows(path)[0]["decision"] == "deny"


def test_ledger_failure_fails_closed_for_allow(tmp_path):
    policy = _Policy()
    ledger = _FailingLedger()
    guard = DestinationGuard(policy, ledger, dns=lambda host: ["93.184.216.34"],
                             dns_timeout_s=None)
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r14", "https://example.com/")
    assert ei.value.code == "ledger_unavailable"


def test_ledger_failure_does_not_mask_deny(tmp_path):
    policy = _Policy()
    guard = DestinationGuard(policy, _FailingLedger(),
                             dns=lambda host: ["93.184.216.34"],
                             dns_timeout_s=None)
    with pytest.raises(BrowserError) as ei:
        guard.check_url("ep-1", "r15", "https://evil.example/")
    assert ei.value.code == "forbidden_origin"


def test_record_result_row_has_web_fetch_shape(tmp_path):
    guard, _, path = _guard(tmp_path)
    guard.record_result(epishu_id="ep-1", request_id="r16",
                        origin="https://example.com", method="GET", status=200,
                        bytes_=12, ip="93.184.216.34")
    guard.record_result(epishu_id="ep-1", request_id="r16",
                        origin="https://example.com", method="GET", status=403,
                        error="upstream_status")
    rows = _rows(path)
    assert rows[0]["decision"] == "allow" and rows[0]["status"] == 200
    assert rows[0]["bytes"] == 12 and rows[0]["reason"] == "result:200"
    assert rows[1]["decision"] == "deny" and rows[1]["reason"] == "result:upstream_status"


def test_single_egress_journal_with_web_fetch(tmp_path):
    """web_fetch (EgressFetcher) и browser_fetch пишут в один ledger-файл."""
    from egress.fetcher import EgressFetcher

    store = PolicyStore(tmp_path / "policy.json", clock=lambda: 100.0)
    store.put_group("web", {"allow": [
        {"origin": "https://example.com", "methods": ["GET"]},
    ]}, actor="admin")
    store.assign("ep-1", "web", actor="admin")
    ledger = EgressLedger(tmp_path / "egress.jsonl", clock=lambda: 100.0)

    class _Verifier:
        def verify(self, token, **kwargs):
            assert token == "test"
            return None

    class _Response:
        status = 200
        body = b"hello"

        def read(self, n):
            return self.body[:n]

    class _Conn:
        def putrequest(self, *args, **kwargs):
            pass

        def putheader(self, *args, **kwargs):
            pass

        def endheaders(self):
            pass

        def getresponse(self):
            return _Response()

        def close(self):
            pass

    fetcher = EgressFetcher(
        store, qatum_verifier=_Verifier(),
        resolver=lambda host: ["93.184.216.34"],
        connection_factory=lambda **kwargs: _Conn(),
    )
    try:
        result = fetcher.fetch(
            "ep-1", "https://example.com/x", qatum="test",
            ledger=ledger, request_id="wf-1",
        )
    finally:
        fetcher.close()
    assert result.body == b"hello"

    guard = DestinationGuard(
        store, ledger, dns=lambda host: ["93.184.216.34"], dns_timeout_s=None,
    )
    guard.check_url("ep-1", "bf-1", "https://example.com/y")

    rows = _rows(tmp_path / "egress.jsonl")
    assert {row["request_id"] for row in rows} == {"wf-1", "bf-1"}
    assert any(row["reason"] == "result:200" for row in rows)
    assert any(row["reason"] == "browser:request:admitted" for row in rows)
