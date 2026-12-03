"""E2E-тест epishu handlers (harness) через реальный MCPUnixServer.

Проверяет СТЫК двух артефактов:
  - handlers из nemeq-harness (MCPUnixServer, store, epishu.*)
  - клиент из nemeq-core (massaru.mcp_client.McpDataClient)

Запуск:
    PYTHONPATH=$(pwd):$NEMEQ_HARNESS_SRC \
      pytest tests/integration/test_epishu_e2e.py -v

    Где NEMEQ_HARNESS_SRC — путь к nemeq-harness/src (дефолт: ../nemeq-harness/src
    от __file__).

Критерий: если сломать 410-путь в сервере — тест краснеет.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# ── Путь к harness: env > relative to __file__ > skip ────────────────────────

_HARNESS_SRC = os.environ.get(
    "NEMEQ_HARNESS_SRC",
    str(Path(__file__).resolve().parents[1] / "nemeq-harness" / "src"),
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # core root

# Проверка: harness доступен?
try:
    # Проверяем через importlib, не бросая ImportError
    import importlib.util
    _spec = importlib.util.find_spec("nemeq_harness", [_HARNESS_SRC])
    _harness_found = _spec is not None
except (ImportError, ModuleNotFoundError):
    _harness_found = False

pytestmark = pytest.mark.skipif(
    not _harness_found,
    reason=f"harness not found: NEMEQ_HARNESS_SRC={_HARNESS_SRC}",
)

# Добавляем harness в path если найден
if _harness_found:
    sys.path.insert(0, _HARNESS_SRC)

# Клиент из CORE
from massaru.mcp_client import McpDataClient, MCPClientError

# Handlers из HARNESS (загружаем лениво — после pytestmark)
if _harness_found:
    from nemeq_harness.epishu import EpishuStore, EpishuStaleGenerationError
    from nemeq_harness.mcp_server import (
        MCPUnixServer,
        MCPHandler,
        epishu_store_set,
        _UID_TO_ACTOR,
        ALLOWED_UIDS,
    )


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def fresh_uid_map():
    """Сбросить UID-карту перед каждым тестом."""
    _UID_TO_ACTOR.clear()
    _euid = os.geteuid()
    _UID_TO_ACTOR[_euid] = "massaru"
    ALLOWED_UIDS.clear()
    ALLOWED_UIDS.add(_euid)
    yield
    _UID_TO_ACTOR.clear()
    ALLOWED_UIDS.clear()


@pytest.fixture
def real_epishu_server(tmp_path):
    """Поднимает РЕАЛЬНЫЙ MCPUnixServer на коротком UDS-пути.

    Socket: /tmp/nqt-XXXX/<short_name>.sock (≤100 символов).
    Store: max_history=3 для 410-тестов.
    """
    store = EpishuStore(max_history=3)
    epishu_store_set(store)

    sock_path = str(tmp_path / "epishu.sock")

    # REAL MCPUnixServer (process_request → SO_PEERCRED → _check_identity)
    server = MCPUnixServer(sock_path, MCPHandler)
    thread = __import__("threading", fromlist=["Thread"]).Thread(
        target=server.serve_forever, daemon=True,
    )
    thread.start()

    yield sock_path, store

    server.shutdown()
    server.server_close()
    try:
        os.unlink(sock_path)
    except OSError:
        pass


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_relist_after_410(real_epishu_server):
    """F15 relist-after-410 flow (core#42).

    1. watch(revision=1) → получает изменения alpha
    2. 5×create → revision 1 prunes (max_history=3)
    3. watch(1) → 410 Gone
    4. list → snapshot всех объектов, revision=R
    5. create beta ПОСЛЕ list
    6. watch(R) → beta пришёл, alpha не потерян (был до list)
    """
    path, store = real_epishu_server
    client = McpDataClient(path)

    # 1. Создаём первый объект и watch
    store.create("alpha", {"type": "awilu", "model": "qwen"})
    result = client.watch(revision=1)
    assert len(result["changes"]) == 1
    assert result["changes"][0]["action"] == "create"
    assert result["changes"][0]["epishu_id"] == "alpha"

    # 2. Создаём 5 объектов → revision 1 станет pruned
    for i in range(2, 7):
        store.create(f"ephem-{i}", {"type": "a"})

    # 3. Watch(revision=1) → 410 Gone
    with pytest.raises(MCPClientError) as exc_info:
        client.watch(revision=1)
    assert exc_info.value.code == "gone"
    assert exc_info.value.status == 410

    # 4. Relist → snapshot всех объектов + revision=R
    list_result = client.list()
    assert len(list_result["items"]) == 6  # alpha + 5 ephemeral
    list_rev = list_result["revision"]
    assert list_rev == 6

    # 5. Добавляем объект ПОСЛЕ list
    store.create("beta", {"type": "awilu", "model": "llama"})

    # 6. Watch с revision=list_rev → получает beta, не теряет alpha
    resume = client.watch(revision=list_rev)
    assert resume["revision"] == list_rev + 1  # current = 7
    ep_ids = {c["epishu_id"] for c in resume["changes"]}
    assert "beta" in ep_ids
    assert "alpha" not in ep_ids  # alpha был до list, не попадает в changes


def test_claim_stale_generation(real_epishu_server):
    """Claim со stale generation → 409 через реального клиента.

    Контроллер: update_spec (generation++) → claim со старой generation.
    Сервер отклоняет → контроллер делает full reconcile.
    """
    path, store = real_epishu_server
    client = McpDataClient(path)

    store.create("test-stale", {"type": "awilu"})
    # update_spec поднимает generation до 2
    store.update_spec("test-stale", {"type": "subur"}, expected_generation=1)

    # Claim с generation=1 (current=2) → 409
    with pytest.raises(MCPClientError) as exc_info:
        client.claim(epishu="test-stale", generation=1)
    assert exc_info.value.code == "conflict"
    assert exc_info.value.status == 409
    assert "stale" in exc_info.value.message.lower() or "generation" in exc_info.value.message.lower()

    # Claim с generation=2 → OK
    result = client.claim(epishu="test-stale", generation=2)
    assert result["status"]["phase"] == "Claimed"
    assert result["status"]["claim"]["generation"] == 2


def test_claim_returns_status_epoch(real_epishu_server):
    """Стык: claim через core-клиент несёт status.epoch (T3.1b2b).

    Контроллер сразу после claim требует status.epoch >= 1, иначе
    ControllerError. Проверяем: create даёт epoch=1, claim с epoch=7
    фиксирует 7, повторный claim с epoch=9 не перетирает зафиксированный.
    """
    path, store = real_epishu_server
    client = McpDataClient(path)

    store.create("ep-epoch", {"type": "awilu"})
    assert store.get("ep-epoch").status.get("epoch") == 1

    first = client.claim(epishu="ep-epoch", generation=1, epoch=7)
    assert first["status"]["phase"] == "Claimed"
    assert first["status"]["epoch"] == 7

    repeat = client.claim(epishu="ep-epoch", generation=1, epoch=9)
    assert repeat["status"]["epoch"] == 7


def test_set_observed_isolation(real_epishu_server):
    """set_observed: phase меняется, spec не меняется, ДРУГОЙ объект не тронут.

    Контроллер обновляет observed_generation.
    spec меняется только от update_spec.
    """
    path, store = real_epishu_server
    client = McpDataClient(path)

    # Создаём целевой и изолированный объекты
    store.create("target", {"type": "awilu", "model": "qwen", "custom": 42})
    store.create("iso-target", {"type": "awilu", "model": "llama", "custom": 99})

    # set_observed на target
    result = client.set_observed(
        epishu="target", phase="Active",
        observed_generation=1, epoch=5, resourceVersion=1,
    )

    # 1. status обновлён
    assert result["status"]["phase"] == "Active"
    assert result["status"]["observed_generation"] == 1

    # 2. spec НЕ изменился
    assert result["spec"] == {"type": "awilu", "model": "qwen", "custom": 42}

    # 3. ДРУГОЙ объект (iso-target) не тронут
    iso_after = store.get("iso-target")
    assert iso_after.id == "iso-target"
    assert iso_after.spec == {"type": "awilu", "model": "llama", "custom": 99}
    # status изолированного объекта не должен измениться
    assert iso_after.status.get("phase") != "Active" or iso_after.status.get("observed_generation") != 1

    # 4. целевой объект spec тоже не изменился
    target_after = store.get("target")
    assert target_after.spec == {"type": "awilu", "model": "qwen", "custom": 42}
    assert target_after.generation == 1  # generation от update_spec, не от set_observed


def test_create_then_watch_claim(real_epishu_server):
    """Стык: create → watch → claim через core-клиент (живой T9.2 путь).

    Проверяет, что data-plane create виден watch и пригоден для claim
    с epoch; дубликат — 409.
    """
    path, store = real_epishu_server
    client = McpDataClient(path)

    obj = client.create(epishu="go", spec={"type": "awilu", "model": "m"})
    assert obj["generation"] == 1
    assert obj["status"]["epoch"] == 1
    assert obj["resourceVersion"] == 1

    page = client.watch(revision=1)
    assert [c["epishu_id"] for c in page["changes"]] == ["go"]
    assert page["revision"] == 1

    claimed = client.claim(epishu="go", generation=1, epoch=3)
    assert claimed["status"]["phase"] == "Claimed"
    assert claimed["status"]["epoch"] == 3

    with pytest.raises(MCPClientError) as exc_info:
        client.create(epishu="go", spec={"type": "awilu"})
    assert exc_info.value.status == 409


def test_controller_processes_real_watch_change(real_epishu_server, tmp_path):
    """Полный живой путь: create → watch → Controller.run_once → set_observed.

    Регрессия: watch-изменение несёт epishu_id/generation, не id; контроллер
    раньше падал invalid epishu id и уходил в рестарт-цикл.
    """
    path, store = real_epishu_server
    client = McpDataClient(path)
    client.create(epishu="go", spec={"kind": "awilu"})

    from massaru.controller import Controller
    ctrl = Controller(client, tmp_path / "state")
    assert ctrl.run_once() == 1

    obj = store.get("go")
    # Без установленного zi-образа reconcile fail-closed: Failed/zi_missing.
    # Главное — контроллер обработал изменение, а не упал на invalid id.
    assert obj.status.get("phase") == "Failed"
    assert obj.status.get("claim", {}).get("generation") == 1
    assert ctrl.cursor >= 1
    # Повтор не падает; watch inclusive, поэтому последнее изменение
    # может обрабатываться повторно (бэклог: cursor+1/exclusive).
    assert ctrl.run_once() >= 1


def test_controller_ready_with_package_sets_observed_generation(
        real_epishu_server, tmp_path):
    """Package-backed объект: run_once → Ready и observed_generation=1.

    Регрессия: observed_generation оставался 0, reconcile не считал
    поколение наблюдённым и повторял план.
    """
    path, store = real_epishu_server
    client = McpDataClient(path)

    from massaru.awilu_package import load_package, materialize_package
    from massaru.layout import epishu_dir

    src = tmp_path / "src"; src.mkdir(); (src / "p.md").write_text("x")
    manifest = {"schema_version": "1.0", "id": "pkg", "prompt": "p.md",
                "tools": [], "limits": {"context": 10, "output": 10}}
    digest, _ = load_package(manifest, src)
    state = tmp_path / "state"
    dest = epishu_dir(state, "pkg") / "materialized"
    materialize_package(manifest, src, dest, package_revision=1)

    client.create("pkg", {"packageRef": "pkg", "packageDigest": digest,
                          "packageRevision": 1, "kind": "awilu", "readOnly": True})
    from massaru.controller import Controller
    ctrl = Controller(client, state)
    assert ctrl.run_once() == 1

    obj = store.get("pkg")
    assert obj.status["phase"] == "Ready"
    assert obj.status["observed_generation"] == 1
