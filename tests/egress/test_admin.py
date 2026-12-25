"""G16-R6 (#322): admin CLI/API + kill switch — pytest, tmp_path, без сети."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import egress.fetcher as fetcher_mod
from egress.admin import AdminAPI, AdminService, RoleRegistry
from egress.admin_uds import serve_admin_uds, uds_call
from egress.babu import BabuError, BabuService
from egress.fetcher import EgressFetcher, FetchError
from egress.killswitch import KillSwitch
from egress.policy import PolicyStore

ROOT = Path(__file__).resolve().parents[2]
GROUP = {"allow": [{"origin": "https://example.org", "methods": ["GET"]}]}
ROLES = {"roles": {"usr_owner": "owner", "usr_admin": "admin",
                   "usr_member": "member"}}


def _setup(tmp_path, fetcher=None):
    policy = PolicyStore(tmp_path / "policy.json")
    ks = KillSwitch(tmp_path / "kill_switch.json")
    roles_path = tmp_path / "roles.json"
    roles_path.write_text(json.dumps(ROLES), encoding="utf-8")
    roles = RoleRegistry(roles_path)
    svc = AdminService(policy, ks, roles, fetcher=fetcher)
    return svc, AdminAPI(svc), policy, ks, roles_path


class _Ledger:
    def __init__(self):
        self.rows = []

    def append(self, **fields):
        self.rows.append(fields)


class _Gate:
    def admit(self, *a, **k):
        raise AssertionError("gate.admit не должен вызываться")


class _Fetcher:
    def __init__(self):
        self.calls = []

    def fetch_gated(self, *a, **k):
        self.calls.append((a, k))
        raise AssertionError("fetch_gated не должен вызываться при kill switch")


class _OkVerifier:
    def __init__(self):
        self.calls = 0

    def verify(self, token, **kw):
        self.calls += 1
        return None


def _authorize_org(svc, api):
    assert api.call("usr_admin", "group.put", name="web", group=GROUP)["ok"]
    assert api.call("usr_owner", "assign", epishu_id="ep-1", group="web")["ok"]


# ---------- роли и мутации ----------

def test_non_admin_denied_403_and_policy_untouched(tmp_path):
    svc, api, policy, ks, _ = _setup(tmp_path)
    r = api.call("usr_member", "group.put", name="web", group=GROUP)
    assert r["ok"] is False and r["http_status"] == 403 and r["code"] == "forbidden"
    assert policy.export_view()["version"] == 0
    r = api.call("", "kill_switch.on")
    assert r["http_status"] == 403
    assert ks.is_enabled() is False
    rows = svc.admin_audit()
    assert rows and rows[-1]["result"] == "deny" and rows[-1]["actor"] == "unknown"


def test_admin_and_owner_allowed_and_audited(tmp_path):
    svc, api, policy, ks, _ = _setup(tmp_path)
    r = api.call("usr_admin", "group.put", name="web", group=GROUP)
    assert r["ok"] and r["result"]["version"] == 1
    r = api.call("usr_owner", "assign", epishu_id="ep-1", group="web")
    assert r["ok"] and r["result"]["version"] == 2
    st = api.call("usr_admin", "status")
    assert st["ok"] and st["result"]["policy_version"] == 2
    assert st["result"]["assignments"] == {"ep-1": "web"}
    assert st["result"]["role"] == "admin"
    assert st["result"]["kill_switch"]["enabled"] is False
    r = api.call("usr_owner", "policy.show")
    assert r["ok"] and r["result"]["version"] == 2
    r = api.call("usr_admin", "unassign", epishu_id="ep-1")
    assert r["ok"] and r["result"]["version"] == 3
    assert policy.assigned_group("ep-1") is None
    audit = api.call("usr_owner", "audit.list", limit=50)["result"]
    actions = [row["action"] for row in audit]
    for expected in ("group.put", "assign", "unassign"):
        assert expected in actions
    assert any(row["action"] == "assign" and row["actor"] == "usr_owner"
               for row in audit)


def test_roles_file_unreadable_fail_closed(tmp_path):
    svc, api, policy, ks, roles_path = _setup(tmp_path)
    roles_path.write_text("{broken", encoding="utf-8")
    r = api.call("usr_admin", "group.put", name="web", group=GROUP)
    assert r["ok"] is False and r["http_status"] == 403
    assert policy.export_view()["version"] == 0


# ---------- kill switch: новые запросы ----------

def test_kill_switch_blocks_new_requests_without_qatum_bypass(tmp_path):
    fetcher = _Fetcher()
    svc, api, policy, ks, _ = _setup(tmp_path)
    _authorize_org(svc, api)
    r = api.call("usr_admin", "kill_switch.on", reason="incident")
    assert r["ok"] and r["result"]["enabled"] is True
    assert ks.is_enabled() is True
    ledger = _Ledger()
    babu = BabuService(fetcher, _Gate(), object(), ledger,
                       kill_switch=ks.is_enabled)
    with pytest.raises(BabuError) as ei:
        babu.handle("ep-1", "https://example.org/x", "GET", "tok")
    assert ei.value.code == "kill_switch" and ei.value.http_status == 503
    assert fetcher.calls == []  # qatum/fetch не вызваны — обхода нет
    assert ledger.rows and ledger.rows[0]["decision"] == "deny"
    assert ledger.rows[0]["reason"] == "kill_switch"
    # выключение возвращает обработку в нормальный путь (вызов дойдёт до fetcher)
    assert api.call("usr_owner", "kill_switch.off", reason="resolved")["ok"]
    assert ks.is_enabled() is False
    with pytest.raises(AssertionError):
        babu.handle("ep-1", "https://example.org/x", "GET", "tok")
    assert len(fetcher.calls) == 1


# ---------- kill switch: отмена активных ----------

class _BlockingConn:
    def __init__(self, started, closed):
        self.started = started
        self.closed = closed

    def putrequest(self, method, path, **kw):
        pass

    def putheader(self, name, value):
        pass

    def endheaders(self):
        pass

    def getresponse(self):
        self.started.set()
        self.closed.wait(timeout=5)
        raise OSError("connection closed by kill switch")

    def close(self):
        self.closed.set()


def test_kill_switch_on_cancels_active_fetch(tmp_path):
    started = threading.Event()
    closed = threading.Event()
    policy = PolicyStore(tmp_path / "policy.json")
    ks = KillSwitch(tmp_path / "kill_switch.json")
    roles_path = tmp_path / "roles.json"
    roles_path.write_text(json.dumps(ROLES), encoding="utf-8")
    fetcher = EgressFetcher(
        policy, kill_switch=ks, qatum_verifier=_OkVerifier(),
        resolver=lambda host: ["93.184.216.34"],
        connection_factory=lambda **kw: _BlockingConn(started, closed),
    )
    svc = AdminService(policy, ks, RoleRegistry(roles_path), fetcher=fetcher)
    api = AdminAPI(svc)
    _authorize_org(svc, api)

    errors: list[Exception] = []
    done = threading.Event()

    def run():
        try:
            fetcher.fetch("ep-1", "https://example.org/x", "GET", qatum="tok")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert started.wait(timeout=3), "запрос не дошёл до сети"
    r = api.call("usr_owner", "kill_switch.on", reason="cancel inflight")
    assert r["ok"] and r["result"]["cancelled"] == 1
    assert done.wait(timeout=3), "активный запрос не отменён"
    assert errors and isinstance(errors[0], FetchError)
    assert errors[0].code == "kill_switch" and errors[0].http_status == 503
    assert closed.is_set()
    fetcher.close()


# ---------- durable state и fail-closed ----------

def test_kill_switch_state_survives_restart(tmp_path):
    path = tmp_path / "kill_switch.json"
    ks = KillSwitch(path)
    ks.enable("usr_admin", "maint")
    again = KillSwitch(path)
    assert again.is_enabled() is True
    assert again.state()["version"] == 1
    assert again.state()["actor"] == "usr_admin"
    again.disable("usr_admin", "done")
    assert KillSwitch(path).is_enabled() is False
    audit = KillSwitch(path).audit()
    assert [row["action"] for row in audit] == ["kill_switch.on", "kill_switch.off"]
    assert audit[0]["actor"] == "usr_admin"


def test_kill_switch_unreadable_state_fail_closed(tmp_path):
    path = tmp_path / "kill_switch.json"
    path.write_text("{not json", encoding="utf-8")
    ks = KillSwitch(path)
    assert ks.is_enabled() is True
    state = ks.state()
    assert state["enabled"] is True and state["readable"] is False
    path.write_text(json.dumps({"enabled": "yes"}), encoding="utf-8")
    assert KillSwitch(path).is_enabled() is True


# ---------- CLI ----------

def _os_user() -> str:
    import pwd as _pwd
    return _pwd.getpwuid(os.getuid()).pw_name


def _cli(*args, env_extra=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "egress.admin", *args],
        cwd=ROOT, capture_output=True, text=True, env=env,
    )


def test_read_calls_and_errors_are_audited(tmp_path):
    svc, api, policy, ks, _ = _setup(tmp_path)
    _authorize_org(svc, api)
    assert api.call("usr_admin", "status")["ok"]
    assert api.call("usr_admin", "policy.show")["ok"]
    assert api.call("usr_admin", "group.show", name="web")["ok"]
    assert api.call("usr_admin", "audit.list", limit=10)["ok"]
    bad = api.call("usr_admin", "group.put", name="bad",
                   group={"allow": [{"origin": "http://insecure"}]})
    assert bad["ok"] is False and bad["code"] == "invalid_origin"
    rows = svc.admin_audit()
    pairs = [(row["action"], row["result"], row["actor"]) for row in rows]
    for read_action in ("status", "policy.show", "group.show", "audit.list"):
        assert (read_action, "ok", "usr_admin") in pairs
    assert ("group.put", "error", "usr_admin") in pairs
    # отказ не-админу тоже в журнале
    assert api.call("usr_member", "status")["http_status"] == 403
    pairs = [(row["action"], row["result"], row["actor"]) for row in svc.admin_audit()]
    assert ("status", "deny", "usr_member") in pairs


def test_cli_admin_flow(tmp_path):
    user = _os_user()
    policy_path = tmp_path / "policy.json"
    roles_path = tmp_path / "roles.json"
    roles_path.write_text(json.dumps({"roles": {user: "owner"}}), encoding="utf-8")
    base = ["--policy", str(policy_path), "--roles", str(roles_path)]

    res = _cli(*base, "group", "put", "web", "--json", json.dumps(GROUP))
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["ok"] is True

    res = _cli(*base, "assign", "ep-1", "web")
    assert res.returncode == 0
    assert json.loads(res.stdout)["result"]["version"] == 2

    res = _cli(*base, "status")
    out = json.loads(res.stdout)
    assert res.returncode == 0 and out["result"]["policy_version"] == 2
    assert out["result"]["actor"] == user

    res = _cli(*base, "kill-switch", "on", "--reason", "cli test")
    out = json.loads(res.stdout)
    assert res.returncode == 0 and out["result"]["enabled"] is True
    assert json.loads((tmp_path / "kill_switch.json").read_text())["enabled"] is True

    res = _cli(*base, "kill-switch", "off")
    assert res.returncode == 0
    res = _cli(*base, "audit", "list", "--limit", "20")
    out = json.loads(res.stdout)
    assert res.returncode == 0
    assert any(row.get("action") == "kill_switch.on" for row in out["result"])


def test_cli_rejects_actor_spoofing_and_non_admin_os_user(tmp_path):
    user = _os_user()
    policy_path = tmp_path / "policy.json"
    roles_path = tmp_path / "roles.json"
    roles_path.write_text(json.dumps({"roles": {user: "owner"}}), encoding="utf-8")
    base = ["--policy", str(policy_path), "--roles", str(roles_path)]
    # подделка идентичности через --actor невозможна: флага нет
    res = _cli(*base, "--actor", "usr_owner", "status")
    assert res.returncode == 2
    # OS-пользователь без админ-роли получает 403
    member_roles = tmp_path / "roles_member.json"
    member_roles.write_text(json.dumps({"roles": {user: "member"}}), encoding="utf-8")
    res = _cli("--policy", str(policy_path), "--roles", str(member_roles),
               "kill-switch", "on")
    out = json.loads(res.stdout)
    assert res.returncode == 1 and out["ok"] is False and out["http_status"] == 403
    assert not (tmp_path / "kill_switch.json").exists()


def test_cli_kill_switch_cancels_inflight_in_gateway_process(tmp_path):
    """CLI в отдельном процессе включает switch → watcher gateway отменяет in-flight."""
    user = _os_user()
    started = threading.Event()
    closed = threading.Event()
    policy = PolicyStore(tmp_path / "policy.json")
    ks = KillSwitch(tmp_path / "kill_switch.json")
    roles_path = tmp_path / "roles.json"
    roles_path.write_text(json.dumps({"roles": {user: "owner",
                                               "usr_owner": "owner",
                                               "usr_admin": "admin",
                                               "usr_member": "member"}}),
                          encoding="utf-8")
    roles = RoleRegistry(roles_path)
    svc = AdminService(policy, ks, roles)
    api = AdminAPI(svc)
    _authorize_org(svc, api)

    fetcher = EgressFetcher(
        policy, kill_switch=ks, qatum_verifier=_OkVerifier(),
        resolver=lambda host: ["93.184.216.34"],
        connection_factory=lambda **kw: _BlockingConn(started, closed),
        kill_switch_poll=0.05,
    )
    errors: list[Exception] = []
    done = threading.Event()

    def run():
        try:
            fetcher.fetch("ep-1", "https://example.org/x", "GET", qatum="tok")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert started.wait(timeout=3), "запрос не дошёл до сети"
    t0 = time.monotonic()
    res = _cli("--policy", str(tmp_path / "policy.json"),
               "--roles", str(roles_path), "--kill-switch", str(tmp_path / "kill_switch.json"),
               "kill-switch", "on", "--reason", "cli from other process")
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(res.stdout)["result"]["enabled"] is True
    assert done.wait(timeout=3), "активный запрос не отменён после CLI kill-switch on"
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"отмена заняла {elapsed:.2f}s — watcher не закрыл соединение"
    assert closed.is_set(), "watcher не закрыл соединение активного запроса"
    assert errors and isinstance(errors[0], FetchError)
    assert errors[0].code == "kill_switch" and errors[0].http_status == 503
    fetcher.close()


# ---------- UDS API: principal из peer credentials (SO_PEERCRED) ----------

def _uds_raw(path: str, payload: dict) -> tuple[int, dict]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(path)
    head = (
        "POST /v1/admin/call HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode("ascii")
    sock.sendall(head + body)
    chunks = []
    while True:
        data = sock.recv(65536)
        if not data:
            break
        chunks.append(data)
    sock.close()
    raw = b"".join(chunks)
    _head, _, payload_raw = raw.partition(b"\r\n\r\n")
    status = int(raw.split(b" ", 2)[1])
    return status, json.loads(payload_raw.decode("utf-8") or "{}")


def test_admin_uds_peercred_actor_not_spoofable(tmp_path):
    user = _os_user()
    policy = PolicyStore(tmp_path / "policy.json")
    ks = KillSwitch(tmp_path / "kill_switch.json")
    roles_path = tmp_path / "roles.json"
    roles_path.write_text(json.dumps({"roles": {user: "member", "usr_owner": "owner"}}),
                          encoding="utf-8")
    svc = AdminService(policy, ks, RoleRegistry(roles_path))
    api = AdminAPI(svc)
    sock_path = str(tmp_path / "admin.sock")
    server = serve_admin_uds(api, sock_path, mode=0o660, dry_run=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # peer = OS-пользователь с ролью member → 403
        out = uds_call(sock_path, "kill_switch.on", {"reason": "uds"})
        assert out["ok"] is False and out["http_status"] == 403
        assert ks.is_enabled() is False
        # попытка передать чужой admin ID в теле → 400 actor_not_accepted, состояние не меняется
        status, out = _uds_raw(sock_path, {"action": "kill_switch.on",
                                           "actor": "usr_owner", "params": {}})
        assert status == 400 and out["code"] == "actor_not_accepted"
        assert ks.is_enabled() is False
        rows = svc.admin_audit()
        spoof = [r for r in rows if r.get("detail") == "actor_not_accepted"]
        assert spoof and spoof[-1]["actor"] == user
        assert spoof[-1]["action"] == "kill_switch.on" and spoof[-1]["result"] == "deny"
        # CLI через UDS (отдельный процесс, тот же OS-пользователь) → 403
        res = _cli("--sock", sock_path, "kill-switch", "on")
        assert res.returncode == 1 and json.loads(res.stdout)["http_status"] == 403
        assert ks.is_enabled() is False
        # роль OS-пользователя = owner → UDS-вызовы разрешены, actor = OS-пользователь
        roles_path.write_text(json.dumps({"roles": {user: "owner"}}), encoding="utf-8")
        out = uds_call(sock_path, "kill_switch.on", {"reason": "uds-owner"})
        assert out["ok"] is True and out["result"]["enabled"] is True
        assert ks.is_enabled() is True
        status, out = _uds_raw(sock_path, {"action": "status", "params": {}})
        assert status == 200 and out["ok"] is True
        assert out["result"]["actor"] == user and out["result"]["role"] == "owner"
        # аудит UDS-вызовов: actor из peercred
        rows = svc.admin_audit()
        assert any(r["action"] == "status" and r["actor"] == user for r in rows)
    finally:
        server.shutdown()
        server.server_close()


# ---------- отмена in-flight на реальном сокете ----------

class _RawSocketConn:
    """Минимальный HTTP-conn поверх реального TCP-сокета (без TLS)."""

    def __init__(self, port: int, **kw):
        self.sock = socket.create_connection(("127.0.0.1", port),
                                             timeout=kw.get("timeout", 5.0))

    def putrequest(self, method, path, **kw):
        pass

    def putheader(self, name, value):
        pass

    def endheaders(self):
        self.sock.sendall(b"GET / HTTP/1.1\r\nHost: example.org\r\n\r\n")

    def getresponse(self):
        data = self.sock.recv(4096)
        if data == b"":
            raise OSError("eof: connection closed")
        raise OSError("unexpected response")

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def test_cli_kill_switch_cancels_inflight_on_real_socket(tmp_path, monkeypatch):
    """Реальный TCP-сокет: CLI в отдельном процессе включает switch → recv прерывается."""
    user = _os_user()
    accepted = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def silent_server():
        try:
            conn, _ = srv.accept()
            accepted.set()
            while conn.recv(1024):
                pass  # «молчащий» сервер: не отвечает, ждёт закрытия
            conn.close()
        except OSError:
            pass

    srv_thread = threading.Thread(target=silent_server, daemon=True)
    srv_thread.start()

    monkeypatch.setattr(fetcher_mod, "classify_ip", lambda value: "public")
    policy = PolicyStore(tmp_path / "policy.json")
    ks = KillSwitch(tmp_path / "kill_switch.json")
    roles_path = tmp_path / "roles.json"
    roles_path.write_text(json.dumps({"roles": {user: "owner",
                                               "usr_owner": "owner",
                                               "usr_admin": "admin"}}),
                          encoding="utf-8")
    svc = AdminService(policy, ks, RoleRegistry(roles_path))
    api = AdminAPI(svc)
    _authorize_org(svc, api)

    fetcher = EgressFetcher(
        policy, kill_switch=ks, qatum_verifier=_OkVerifier(),
        resolver=lambda host: ["127.0.0.1"],
        connection_factory=lambda **kw: _RawSocketConn(port),
        kill_switch_poll=0.05,
    )
    errors: list[Exception] = []
    done = threading.Event()

    def run():
        try:
            fetcher.fetch("ep-1", "https://example.org/x", "GET", qatum="tok")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert accepted.wait(timeout=3), "соединение не дошло до реального сокета"
    t0 = time.monotonic()
    res = _cli("--policy", str(tmp_path / "policy.json"), "--roles", str(roles_path),
               "kill-switch", "on", "--reason", "real socket")
    assert res.returncode == 0, res.stdout + res.stderr
    assert done.wait(timeout=3), "blocking recv не прерван после CLI kill-switch on"
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"отмена заняла {elapsed:.2f}s"
    assert errors and isinstance(errors[0], FetchError)
    assert errors[0].code == "kill_switch" and errors[0].http_status == 503
    fetcher.close()
    srv.close()


def test_admin_uds_entrypoint_serves_and_cli_uses_socket(tmp_path):
    """Штатный запуск сервера (`python3 -m egress.admin_uds`) + CLI --sock без ручного старта."""
    user = _os_user()
    policy_path = tmp_path / "policy.json"
    roles_path = tmp_path / "roles.json"
    roles_path.write_text(json.dumps({"roles": {user: "owner"}}), encoding="utf-8")
    # Каталог сокета заранее не создаём: entry point должен подготовить его сам.
    sock_path = tmp_path / "run" / "babu" / "admin.sock"
    assert not sock_path.parent.exists()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.Popen(
        [sys.executable, "-m", "egress.admin_uds",
         "--policy", str(policy_path), "--roles", str(roles_path),
         "--kill-switch", str(tmp_path / "kill_switch.json"), "--sock", str(sock_path)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not sock_path.exists():
            assert proc.poll() is None, f"сервер завершился: {proc.stderr.read() if proc.stderr else ''}"
            time.sleep(0.05)
        assert sock_path.exists(), "UDS-сокет не создан штатным запуском"
        res = _cli("--sock", str(sock_path), "kill-switch", "on", "--reason", "entrypoint")
        assert res.returncode == 0, res.stdout + res.stderr
        assert json.loads(res.stdout)["result"]["enabled"] is True
        assert json.loads((tmp_path / "kill_switch.json").read_text())["enabled"] is True
        res = _cli("--sock", str(sock_path), "status")
        out = json.loads(res.stdout)
        assert res.returncode == 0 and out["result"]["actor"] == user
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
