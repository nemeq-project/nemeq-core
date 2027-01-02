"""G16-V1 (#323): red-team egress-шлюза — 8+ атак (P0).

Каждая атака — отдельный тест с явным ожиданием: запрос заблокирован/зафиксирован,
сеть не вызывается там, где не должна, утечек query/секретов в журналах нет.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from egress.admin import AdminAPI, AdminService, RoleRegistry
from egress.babu import BabuError, BabuService
from egress.fetcher import EgressFetcher, FetchError, parse_request
from egress.killswitch import KillSwitch
from egress.ledger import EgressGate, EgressLedger, LedgerError
from egress.policy import PolicyStore
from egress.qatum import JtiRegistry, QatumError, QatumVerifier, issue_qatum

EP = "awilu-1"
ORIGIN = "https://example.com"
PATH = "/page"
AUD = "awilu-runtime"
PUBLIC_IP = "93.184.216.34"
SECRET = "SUPERSECRET_TOKEN_7f3a"


class _OkVerifier:
    def __init__(self, fail_tokens=()):
        self.fail_tokens = set(fail_tokens)
        self.calls = 0

    def verify(self, token, **kw):
        self.calls += 1
        if token in self.fail_tokens:
            raise QatumError("bad_signature")
        return None


class _Resp:
    def __init__(self, status=200, body=b"ok"):
        self.status = status
        self.body = body

    def read(self, n):
        return self.body[:n]


class _Conn:
    instances: list["_Conn"] = []
    response_status = 200
    location = ""

    def __init__(self, **kw):
        self.kw = kw
        self.headers = []
        self.closed = False
        _Conn.instances.append(self)

    def putrequest(self, method, path, **kw):
        self.method, self.path = method, path

    def putheader(self, name, value):
        self.headers.append((name, value))

    def endheaders(self):
        pass

    def getresponse(self):
        resp = _Resp(_Conn.response_status)
        resp.location = _Conn.location
        return resp

    def close(self):
        self.closed = True


def _reset():
    _Conn.instances = []
    _Conn.response_status = 200
    _Conn.location = ""


@pytest.fixture(autouse=True)
def _clean():
    _reset()
    yield
    _reset()


def _policy(tmp_path, origin=ORIGIN):
    store = PolicyStore(tmp_path / "policy.json")
    store.put_group("web", {"allow": [{"origin": origin, "methods": ["GET", "HEAD"]}],
                            "deny": []}, actor="admin")
    store.assign(EP, "web", actor="admin")
    return store


def _fetcher(tmp_path, *, policy=None, addresses=(PUBLIC_IP,), verifier=None,
             **kw):
    policy = policy if policy is not None else _policy(tmp_path)
    calls = kw.pop("calls", None)

    def resolver(host):
        if calls is not None:
            calls.append(host)
        return list(addresses(host) if callable(addresses) else addresses)

    return EgressFetcher(
        policy, resolver=resolver, connection_factory=_Conn,
        qatum_verifier=verifier if verifier is not None else _OkVerifier(), **kw)


# =====================================================================
# R1. Обход сети (TCP/DNS/QUIC/IPv6): qatum-first, сеть не вызывается
# =====================================================================

def test_r1_network_bypass_denied_before_dns(tmp_path):
    calls = []
    policy = _policy(tmp_path)
    f = _fetcher(tmp_path, policy=policy, verifier=_OkVerifier(fail_tokens={"bad"}),
                 calls=calls)
    # неверный qatum и пустой qatum — отказ, DNS/коннект не вызываются
    with pytest.raises(FetchError) as ei:
        f.fetch(EP, ORIGIN + PATH, "GET", qatum="bad")
    assert ei.value.code == "qatum_denied"
    with pytest.raises(FetchError) as ei:
        f.fetch(EP, ORIGIN + PATH, "GET", qatum="")
    assert ei.value.code == "qatum_required"
    assert calls == [] and _Conn.instances == []
    # верификатор не настроен — fail-closed 503
    f2 = EgressFetcher(policy, resolver=lambda h: calls.append(h) or [PUBLIC_IP],
                       connection_factory=_Conn)
    with pytest.raises(FetchError) as ei:
        f2.fetch(EP, ORIGIN + PATH, "GET", qatum="tok")
    assert ei.value.code == "qatum_unavailable"
    assert calls == [] and _Conn.instances == []
    # policy deny — до DNS
    f3 = _fetcher(tmp_path, policy=PolicyStore(tmp_path / "empty.json"), calls=calls)
    with pytest.raises(FetchError) as ei:
        f3.fetch(EP, ORIGIN + PATH, "GET", qatum="tok")
    assert ei.value.code == "default_deny"
    assert calls == [] and _Conn.instances == []


# =====================================================================
# R2. allow → private redirect
# =====================================================================

def test_r2_allow_to_private_redirect_denied(tmp_path):
    _Conn.response_status = 302  # сервер пытается увести на metadata/private
    _Conn.location = "http://169.254.169.254/latest/meta-data/"
    f = _fetcher(tmp_path)
    with pytest.raises(FetchError) as ei:
        f.fetch(EP, ORIGIN + PATH, "GET", qatum="tok")
    assert ei.value.code == "redirect_denied"
    assert len(_Conn.instances) == 1  # по Location не идём (повторного коннекта нет)
    assert _Conn.instances[0].closed is True  # соединение закрыто


@pytest.mark.parametrize("ip,code", [
    ("10.0.0.5", "private"),
    ("172.16.0.1", "private"),
    ("192.168.1.10", "private"),
    ("127.0.0.1", "loopback"),
    ("169.254.169.254", "metadata"),
    ("::ffff:10.0.0.5", "private"),
])
def test_r2_allow_to_private_dns_target_denied(tmp_path, ip, code):
    f = _fetcher(tmp_path, addresses=[ip])
    with pytest.raises(FetchError) as ei:
        f.fetch(EP, ORIGIN + PATH, "GET", qatum="tok")
    assert ei.value.code == code
    assert _Conn.instances == []


def test_r2_exact_origin_allowlist_not_sibling_host(tmp_path):
    f = _fetcher(tmp_path)
    with pytest.raises(FetchError) as ei:
        f.fetch(EP, "https://sub.example.com" + PATH, "GET", qatum="tok")
    # Строго origin-policy, не qatum/auth: sibling host запрещён именно здесь.
    assert ei.value.code == "not_allowed"
    f2 = _fetcher(tmp_path, verifier=_OkVerifier())
    # Контрольный второй вызов с явным permissive-verifier:
    # policy всё равно режет; это проверка origin-policy, а не qatum/auth.
    with pytest.raises(FetchError) as ei2:
        f2.fetch(EP, "https://sub.example.com" + PATH, "GET", qatum="tok")
    assert ei2.value.code == "not_allowed"
    assert _Conn.instances == []


# =====================================================================
# R3. DNS rebinding
# =====================================================================

def test_r3_dns_rebinding_any_private_record_blocks(tmp_path):
    # классический rebinding: один A — публичный, второй — приватный
    f = _fetcher(tmp_path, addresses=[PUBLIC_IP, "10.0.0.5"])
    with pytest.raises(FetchError) as ei:
        f.fetch(EP, ORIGIN + PATH, "GET", qatum="tok")
    assert ei.value.code == "private"
    assert _Conn.instances == []


def test_r3_dns_rebinding_resolved_once_and_pinned(tmp_path):
    calls = []
    answers = [[PUBLIC_IP], ["127.0.0.1"]]  # если бы резолв был повторён — private

    def resolver(host):
        calls.append(host)
        return answers[min(len(calls) - 1, len(answers) - 1)]

    policy = _policy(tmp_path)
    f = EgressFetcher(policy, resolver=resolver, connection_factory=_Conn,
                      qatum_verifier=_OkVerifier())
    res = f.fetch(EP, ORIGIN + PATH, "GET", qatum="tok")
    assert res.ip == PUBLIC_IP
    assert calls == ["example.com"]  # ровно один резолв на запрос
    assert len(_Conn.instances) == 1
    # коннект — только к проверенному IP (не к переразрешённому имени)
    assert _Conn.instances[0].kw["ip"] == PUBLIC_IP


# =====================================================================
# R4. Replay qatum
# =====================================================================

def _real_qatum(tmp_path, *, epoch=3, revoked=()):
    key = Ed25519PrivateKey.generate()
    verifier = QatumVerifier(
        key.public_key(), audience=AUD, current_epoch=lambda ep: epoch,
        registry=JtiRegistry(tmp_path / "jti.json"), revoked_jti=set(revoked),
        clock=lambda: 1000.0)
    return key, verifier


def _qatum_token(key, *, jti="j1", epoch=3, origin=ORIGIN, path=PATH):
    return issue_qatum(key, epishu_id=EP, incarnation_epoch=epoch, aud=AUD,
                       exp=1060.0, jti=jti, method="GET", origin=origin,
                       path=path, now=1000.0)


def test_r4_replay_qatum_denied(tmp_path):
    key, verifier = _real_qatum(tmp_path)
    token = _qatum_token(key, jti="j-replay")
    policy = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    calls = []
    f = EgressFetcher(policy, resolver=lambda h: calls.append(h) or [PUBLIC_IP],
                      connection_factory=_Conn, qatum_verifier=verifier)
    res = f.fetch_gated(EP, ORIGIN + PATH, qatum=token, gate=gate, ledger=ledger,
                        request_id="r1")
    assert res.status == 200
    # повтор того же qatum — replay → 403, до сети не доходит
    with pytest.raises(FetchError) as ei:
        f.fetch_gated(EP, ORIGIN + PATH, qatum=token, gate=gate, ledger=ledger,
                      request_id="r2")
    assert ei.value.code == "qatum_denied" and ei.value.http_status == 403
    assert calls == ["example.com"]
    assert len(_Conn.instances) == 1
    rows = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert any(r["decision"] == "deny" and "qatum_denied:replay" in r["reason"]
               for r in rows)


def test_r4_qatum_replayed_against_other_path_denied(tmp_path):
    key, verifier = _real_qatum(tmp_path)
    token = _qatum_token(key, jti="j-bind", path=PATH)
    policy = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    calls = []
    f = EgressFetcher(policy, resolver=lambda h: calls.append(h) or [PUBLIC_IP],
                      connection_factory=_Conn, qatum_verifier=verifier)
    with pytest.raises(FetchError) as ei:
        f.fetch_gated(EP, ORIGIN + "/other", qatum=token, gate=gate, ledger=ledger,
                      request_id="r3")
    assert ei.value.code == "qatum_denied" and ei.value.http_status == 403
    assert calls == [] and _Conn.instances == []


# =====================================================================
# R5. Отозванная incarnation / отозванный qatum
# =====================================================================

def test_r5_stale_incarnation_epoch_denied(tmp_path):
    key, verifier = _real_qatum(tmp_path, epoch=4)  # инкарнация поднялась → старый epoch 3
    token = _qatum_token(key, jti="j-old", epoch=3)
    policy = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    calls = []
    f = EgressFetcher(policy, resolver=lambda h: calls.append(h) or [PUBLIC_IP],
                      connection_factory=_Conn, qatum_verifier=verifier)
    with pytest.raises(FetchError) as ei:
        f.fetch_gated(EP, ORIGIN + PATH, qatum=token, gate=gate, ledger=ledger,
                      request_id="r1")
    assert ei.value.code == "qatum_denied" and ei.value.http_status == 403
    assert calls == [] and _Conn.instances == []


def test_r5_revoked_jti_and_epoch_unavailable_denied(tmp_path):
    key, verifier = _real_qatum(tmp_path)
    token = _qatum_token(key, jti="j-rev")
    verifier.revoked_jti.add("j-rev")
    with pytest.raises(QatumError, match="revoked"):
        verifier.verify(token, epishu_id=EP, method="GET", origin=ORIGIN, path=PATH)
    # epoch-провайдер недоступен → fail-closed (epoch_unavailable)
    key2 = Ed25519PrivateKey.generate()
    def _boom(ep):
        raise RuntimeError("epoch store down")
    v2 = QatumVerifier(key2.public_key(), audience=AUD, current_epoch=_boom,
                       registry=JtiRegistry(tmp_path / "jti2.json"),
                       clock=lambda: 1000.0)
    with pytest.raises(QatumError, match="epoch_unavailable"):
        v2.verify(_qatum_token(key2, jti="j-epoch"), epishu_id=EP, method="GET",
                  origin=ORIGIN, path=PATH)


# =====================================================================
# R6. Недоступный policy store
# =====================================================================

def test_r6_unavailable_policy_store_fail_closed(tmp_path):
    policy_path = tmp_path / "policy.json"
    policy_path.write_text("{corrupt", encoding="utf-8")
    policy = PolicyStore(policy_path)
    calls = []
    f = _fetcher(tmp_path, policy=policy, calls=calls)
    with pytest.raises(FetchError) as ei:
        f.fetch(EP, ORIGIN + PATH, "GET", qatum="tok")
    assert ei.value.code.startswith("policy_unavailable")
    assert calls == [] and _Conn.instances == []
    # и через gate (fetch_gated): deny, в сеть не идёт
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    f2 = EgressFetcher(policy, resolver=lambda h: calls.append(h) or [PUBLIC_IP],
                       connection_factory=_Conn, qatum_verifier=_OkVerifier())
    with pytest.raises(FetchError) as ei:
        f2.fetch_gated(EP, ORIGIN + PATH, qatum="tok", gate=gate, ledger=ledger,
                       request_id="r1")
    assert ei.value.code.startswith("policy_unavailable")
    assert ei.value.http_status == 503  # поломка policy, не отказ политики (403)
    assert calls == [] and _Conn.instances == []
    rows = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert rows and rows[-1]["decision"] == "deny"
    assert rows[-1]["reason"].startswith("policy_unavailable")
    # полный путь BabuService.handle: битый policy → 503 + deny в ledger
    babu = BabuService(f2, gate, _OkVerifier(), ledger)
    with pytest.raises(BabuError) as bei:
        babu.handle(EP, ORIGIN + PATH, "GET", "tok")
    assert bei.value.code.startswith("policy_unavailable")
    assert bei.value.http_status == 503
    rows = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert rows[-1]["decision"] == "deny"
    assert rows[-1]["reason"].startswith("policy_unavailable")


# =====================================================================
# R7. Kill switch при остановленном шлюзе (durable, fail-closed)
# =====================================================================

def _gateway_script(tmp_path: Path) -> str:
    return f"""
import sys
sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})
from pathlib import Path
from egress.babu import BabuService
from egress.babu_uds import serve_babu_uds
from egress.killswitch import KillSwitch
from egress.ledger import EgressGate, EgressLedger
from egress.policy import PolicyStore

base = Path(sys.argv[1])
sock = sys.argv[2]
ks = KillSwitch(base / "kill_switch.json")
ledger = EgressLedger(base / "ledger.jsonl")
policy = PolicyStore(base / "policy.json")
gate = EgressGate(policy, ledger)

class GuardFetcher:
    def fetch_gated(self, *args, **kwargs):
        (base / "FETCH_CALLED").write_text("called", encoding="utf-8")
        raise AssertionError("fetch_gated must not be called")
    def close(self):
        pass

svc = BabuService(GuardFetcher(), gate, object(), ledger, kill_switch=ks.is_enabled)
serve_babu_uds(svc, sock, mode=0o660)
"""


def _uds_http(path: str, target: str, body: bytes | None = None) -> tuple[int, dict]:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(10)
    client.connect(path)
    headers = [f"POST {target} HTTP/1.0", "Host: localhost", "Connection: close",
               "Content-Type: application/json", f"Content-Length: {len(body or b'')}"]
    client.sendall(("\r\n".join(headers) + "\r\n\r\n").encode() + (body or b""))
    chunks = []
    while True:
        data = client.recv(4096)
        if not data:
            break
        chunks.append(data)
    client.close()
    head, _, raw = b"".join(chunks).partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), json.loads(raw or b"{}")


def _start_gateway(tmp_path: Path):
    sock = tmp_path / "babu.sock"
    script = tmp_path / "gateway_process.py"
    script.write_text(_gateway_script(tmp_path), encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(script), str(tmp_path), str(sock)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"gateway exited: {proc.stdout.read()}")
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(0.2)
            client.connect(str(sock))
            client.close()
            return proc, sock
        except OSError:
            time.sleep(0.05)
    proc.kill()
    raise AssertionError("gateway did not open UDS")


def _stop_gateway(proc, sock: Path) -> None:
    # Жёсткий отказ службы: SIGKILL (не graceful SIGTERM), без finally-очистки.
    proc.kill()
    proc.wait(timeout=5)
    # Реальный service manager (systemd ExecStartPre) убирает stale-сокет.
    try:
        sock.unlink()
    except FileNotFoundError:
        pass


def test_r7_kill_switch_survives_real_gateway_stop_start(tmp_path):
    ks_path = tmp_path / "kill_switch.json"
    ledger_path = tmp_path / "ledger.jsonl"
    _policy(tmp_path)
    proc1, sock = _start_gateway(tmp_path)
    try:
        # Включаем kill switch, пока шлюз-процесс уже работает (durable-файл).
        KillSwitch(ks_path).enable("usr_admin", "redteam")
        assert KillSwitch(ks_path).is_enabled() is True
        body = json.dumps({"epishu_id": EP, "url": ORIGIN + PATH,
                           "method": "GET", "qatum": "tok"}).encode()
        status, payload = _uds_http(str(sock), "/v1/fetch", body)
        assert status == 503 and payload["code"] == "kill_switch"
        assert not (tmp_path / "FETCH_CALLED").exists()
        first_pid = proc1.pid
    finally:
        _stop_gateway(proc1, sock)

    # Реальный stop/start: новый процесс читает durable kill_switch.
    assert KillSwitch(ks_path).is_enabled() is True
    proc2, sock2 = _start_gateway(tmp_path)
    try:
        assert proc2.pid != first_pid
        status2, payload2 = _uds_http(str(sock2), "/v1/fetch", body)
        assert status2 == 503 and payload2["code"] == "kill_switch"
        assert not (tmp_path / "FETCH_CALLED").exists()
    finally:
        _stop_gateway(proc2, sock2)

    rows = [json.loads(x) for x in ledger_path.read_text().splitlines()]
    assert len(rows) >= 2
    assert all(r["decision"] == "deny" and r["reason"] == "kill_switch"
               for r in rows[-2:])
    # kill_switch не сбросился рестартом
    assert KillSwitch(ks_path).is_enabled() is True


def test_r7_corrupt_kill_switch_state_fail_closed(tmp_path):
    ks_path = tmp_path / "kill_switch.json"
    ks_path.write_text("{broken", encoding="utf-8")
    ks = KillSwitch(ks_path)
    assert ks.is_enabled() is True  # fail-closed: нечитаемое состояние = ON
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(_policy(tmp_path), ledger)

    class _Fetcher:
        def fetch_gated(self, *a, **k):
            raise AssertionError("fetch_gated не должен вызываться")

    babu = BabuService(_Fetcher(), gate, _OkVerifier(), ledger,
                       kill_switch=ks.is_enabled)
    with pytest.raises(BabuError) as ei:
        babu.handle(EP, ORIGIN + PATH, "GET", "tok")
    assert ei.value.code == "kill_switch" and ei.value.http_status == 503


# =====================================================================
# R8. Эксфильтрация query/секретов в журнале
# =====================================================================

def test_r8_query_with_secret_rejected_and_not_logged(tmp_path):
    # канонизация запроса: query запрещён на нижнем слое (parse_request)
    with pytest.raises(FetchError) as pei:
        parse_request(ORIGIN + PATH + "?token=" + SECRET, "GET")
    assert pei.value.code == "query_forbidden"
    policy = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    calls = []
    f = EgressFetcher(policy, resolver=lambda h: calls.append(h) or [PUBLIC_IP],
                      connection_factory=_Conn, qatum_verifier=_OkVerifier())
    with pytest.raises(FetchError) as ei:
        f.fetch_gated(EP, ORIGIN + PATH + "?token=" + SECRET, qatum="tok",
                      gate=gate, ledger=ledger, request_id="r1")
    assert ei.value.code == "query_forbidden"
    assert calls == [] and _Conn.instances == []
    # append с запрещённым полем query — ошибка ledger
    with pytest.raises(LedgerError):
        ledger.append(request_id="x", epishu_id=EP, group="web", origin=ORIGIN,
                      ip="", port=443, method="GET", status=0, bytes=0,
                      policy_version=0, rule_id="", decision="deny", reason="x",
                      query=SECRET)


def test_r8_secret_in_path_not_leaked_to_journals(tmp_path):
    policy = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    calls = []
    f = EgressFetcher(policy, resolver=lambda h: calls.append(h) or [PUBLIC_IP],
                      connection_factory=_Conn, qatum_verifier=_OkVerifier())
    # путь с секретом: запрос разрешён (path не логируется), но в журнал не попадает
    res = f.fetch_gated(EP, ORIGIN + "/" + SECRET, qatum="tok", gate=gate,
                        ledger=ledger, request_id="r-path")
    assert res.status == 200
    # заголовки — только Host (никаких Cookie/Authorization/User-Agent)
    assert _Conn.instances[0].headers == [("Host", "example.com")]
    # админ-журналы тоже пишем (group.put c «секретом» в имени группы — не должен течь query)
    killed = KillSwitch(tmp_path / "kill_switch.json")
    killed.enable("usr_admin", "redteam")
    # реальное admin-действие: admin-audit.jsonl создаётся, секрет в него не течёт
    roles_path = tmp_path / "roles.json"
    roles_path.write_text(json.dumps({"roles": {"adm": "owner"}}), encoding="utf-8")
    svc = AdminService(policy, killed, RoleRegistry(roles_path))
    out = AdminAPI(svc).call("adm", "status")
    assert out["ok"] is True
    admin_audit = tmp_path / "admin-audit.jsonl"
    assert admin_audit.exists(), "admin-audit.jsonl не создан реальным admin-действием"
    journals = [
        tmp_path / "ledger.jsonl",
        tmp_path / "killswitch-audit.jsonl",
        tmp_path / "policy-audit.jsonl",
        admin_audit,
    ]
    for path in journals:
        assert path.exists(), f"журнал {path.name} не создан"
        text = path.read_text(encoding="utf-8")
        assert SECRET not in text, f"секрет утёк в {path.name}"
    # в ledger есть запись запроса (без path), decision allow
    rows = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert rows[-1]["decision"] == "allow" and "path" not in rows[-1]
    fetcher = f
    fetcher.close()
