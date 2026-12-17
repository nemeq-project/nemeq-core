"""G17-R5 / #348: реестр внешних инкарнаций и durable-эпоха.

DoD: второй attach отклонён; старый и «будущий» epoch отклонены;
reconnect не меняет generation.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from massaru.bindings import (
    BindError,
    BindingNotFound,
    BindingRegistry,
    BindingRevoked,
    SecondAttach,
)
from massaru.epochs import (
    EpochConflict,
    EpochCorrupt,
    EpochMismatch,
    EpochStore,
    epoch_file,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def store(tmp_path: Path) -> EpochStore:
    return EpochStore(tmp_path)


@pytest.fixture()
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture()
def registry(tmp_path: Path, clock: FakeClock) -> BindingRegistry:
    return BindingRegistry(tmp_path, clock=clock)


def _attach(registry: BindingRegistry, **over):
    args = dict(
        epishu_id="ep-1",
        awilu_slug="hugin",
        harness="opencode",
        host="host-a",
        workspace="/ws",
        session_id="s-1",
    )
    args.update(over)
    return registry.attach(**args)


# --- EpochStore ---------------------------------------------------------


def test_read_missing_file_is_epoch_zero(store: EpochStore, tmp_path: Path) -> None:
    record = store.read("ep-1")
    assert record.epoch == 0
    assert record.incarnation_id == ""
    assert not epoch_file(tmp_path, "ep-1").exists()


def test_bump_increments_and_persists(store: EpochStore, tmp_path: Path) -> None:
    assert store.bump("ep-1", expected=0, incarnation_id="inc-1").epoch == 1
    assert store.bump("ep-1", expected=1, incarnation_id="inc-2").epoch == 2
    on_disk = json.loads(epoch_file(tmp_path, "ep-1").read_text(encoding="utf-8"))
    assert on_disk["epoch"] == 2
    assert on_disk["incarnation_id"] == "inc-2"


def test_bump_cas_conflict_leaves_file(store: EpochStore, tmp_path: Path) -> None:
    store.bump("ep-1", expected=0, incarnation_id="inc-1")
    store.bump("ep-1", expected=1, incarnation_id="inc-2")
    before = epoch_file(tmp_path, "ep-1").read_text(encoding="utf-8")
    with pytest.raises(EpochConflict) as exc:
        store.bump("ep-1", expected=0, incarnation_id="inc-3")
    assert exc.value.code == "cas_conflict"
    assert epoch_file(tmp_path, "ep-1").read_text(encoding="utf-8") == before


def test_check_accepts_current(store: EpochStore) -> None:
    store.bump("ep-1", expected=0, incarnation_id="inc-1")
    store.check("ep-1", epoch=1, incarnation_id="inc-1")


def test_check_rejects_old_epoch(store: EpochStore) -> None:
    store.bump("ep-1", expected=0, incarnation_id="inc-1")
    store.bump("ep-1", expected=1, incarnation_id="inc-2")
    with pytest.raises(EpochMismatch) as exc:
        store.check("ep-1", epoch=1, incarnation_id="inc-2")
    assert exc.value.code == "epoch_mismatch"


def test_check_rejects_future_epoch(store: EpochStore) -> None:
    store.bump("ep-1", expected=0, incarnation_id="inc-1")
    with pytest.raises(EpochMismatch) as exc:
        store.check("ep-1", epoch=2, incarnation_id="inc-1")
    assert exc.value.code == "epoch_mismatch"


def test_check_rejects_foreign_incarnation(store: EpochStore) -> None:
    store.bump("ep-1", expected=0, incarnation_id="inc-1")
    with pytest.raises(EpochMismatch) as exc:
        store.check("ep-1", epoch=1, incarnation_id="inc-other")
    assert exc.value.code == "incarnation_mismatch"


def test_read_corrupt_json(store: EpochStore, tmp_path: Path) -> None:
    path = epoch_file(tmp_path, "ep-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(EpochCorrupt) as exc:
        store.read("ep-1")
    assert exc.value.code == "corrupt"


@pytest.mark.parametrize("bad", [True, "7", -1, None])
def test_read_rejects_bad_epoch_value(
    store: EpochStore, tmp_path: Path, bad
) -> None:
    path = epoch_file(tmp_path, "ep-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"epishu_id": "ep-1", "epoch": bad, "incarnation_id": "x"}),
        encoding="utf-8",
    )
    with pytest.raises(EpochCorrupt) as exc:
        store.read("ep-1")
    assert exc.value.code == "corrupt"


# --- attach / generation / epoch ---------------------------------------


def test_first_attach(registry: BindingRegistry) -> None:
    binding = _attach(registry)
    assert binding.generation == 1
    assert binding.status == "active"
    assert binding.incarnation_id
    assert registry.epoch_store.current_epoch("ep-1") == 1


def test_second_attach_same_host_is_reconnect(registry: BindingRegistry) -> None:
    """Reconnect: та же инкарнация, generation не меняется, эпоха не растёт."""
    first = _attach(registry)
    registry.clock.advance(5.0)
    again = _attach(registry, session_id="s-2")
    assert again.generation == first.generation == 1
    assert again.incarnation_id == first.incarnation_id
    assert again.created_at == first.created_at
    assert again.last_seen > first.last_seen
    assert again.session_id == "s-2"
    assert registry.epoch_store.current_epoch("ep-1") == 1


def test_second_attach_other_host_rejected(registry: BindingRegistry) -> None:
    first = _attach(registry)
    with pytest.raises(SecondAttach) as exc:
        _attach(registry, host="host-b")
    assert exc.value.code == "second_attach"
    still = registry.get("ep-1")
    assert still is not None
    assert still.generation == first.generation
    assert still.incarnation_id == first.incarnation_id
    assert still.host == "host-a"


def test_second_attach_other_epishu_same_zi_rejected(
    registry: BindingRegistry,
) -> None:
    _attach(registry)
    with pytest.raises(SecondAttach) as exc:
        _attach(registry, epishu_id="ep-2")
    assert exc.value.code == "second_attach"
    assert registry.get("ep-2") is None


def test_attach_after_detach_bumps_generation_and_epoch(
    registry: BindingRegistry,
) -> None:
    first = _attach(registry)
    registry.detach(epishu_id="ep-1", incarnation_id=first.incarnation_id)
    second = _attach(registry)
    assert second.generation == 2
    assert second.incarnation_id != first.incarnation_id
    assert registry.epoch_store.current_epoch("ep-1") == 2


def test_reconnect_method_keeps_generation(registry: BindingRegistry) -> None:
    first = _attach(registry)
    registry.clock.advance(2.0)
    again = registry.reconnect(epishu_id="ep-1", harness="opencode", host="host-a")
    assert again.generation == first.generation
    assert again.incarnation_id == first.incarnation_id
    assert again.last_seen > first.last_seen


def test_reconnect_rejects_foreign_host(registry: BindingRegistry) -> None:
    _attach(registry)
    with pytest.raises(SecondAttach):
        registry.reconnect(epishu_id="ep-1", harness="opencode", host="host-b")


# --- heartbeat / epoch fencing -----------------------------------------


def test_heartbeat_keeps_generation(registry: BindingRegistry) -> None:
    first = _attach(registry)
    registry.clock.advance(1.0)
    beat = registry.heartbeat(
        epishu_id="ep-1", incarnation_id=first.incarnation_id, epoch=1
    )
    assert beat.generation == first.generation
    assert beat.last_seen > first.last_seen


def test_heartbeat_rejects_old_epoch(registry: BindingRegistry) -> None:
    first = _attach(registry)
    registry.detach(epishu_id="ep-1", incarnation_id=first.incarnation_id)
    second = _attach(registry)  # эпоха стала 2
    with pytest.raises(EpochMismatch) as exc:
        registry.heartbeat(
            epishu_id="ep-1", incarnation_id=second.incarnation_id, epoch=1
        )
    assert exc.value.code == "epoch_mismatch"


def test_heartbeat_rejects_future_epoch(registry: BindingRegistry) -> None:
    first = _attach(registry)
    with pytest.raises(EpochMismatch) as exc:
        registry.heartbeat(
            epishu_id="ep-1", incarnation_id=first.incarnation_id, epoch=9
        )
    assert exc.value.code == "epoch_mismatch"


def test_heartbeat_rejects_foreign_incarnation(registry: BindingRegistry) -> None:
    _attach(registry)
    with pytest.raises(BindError) as exc:
        registry.heartbeat(epishu_id="ep-1", incarnation_id="nope", epoch=1)
    assert exc.value.code == "incarnation_mismatch"


def test_heartbeat_unknown_binding(registry: BindingRegistry) -> None:
    with pytest.raises(BindingNotFound):
        registry.heartbeat(epishu_id="ep-9", incarnation_id="x", epoch=0)


# --- detach / revoke ----------------------------------------------------


def test_detach_marks_sleep(registry: BindingRegistry) -> None:
    first = _attach(registry)
    detached = registry.detach(epishu_id="ep-1", incarnation_id=first.incarnation_id)
    assert detached.status == "sleep"
    assert registry.epoch_store.current_epoch("ep-1") == 1


def test_detach_rejects_foreign_incarnation(registry: BindingRegistry) -> None:
    _attach(registry)
    with pytest.raises(BindError) as exc:
        registry.detach(epishu_id="ep-1", incarnation_id="nope")
    assert exc.value.code == "incarnation_mismatch"


def test_revoke_blocks_attach_and_bumps_epoch(registry: BindingRegistry) -> None:
    first = _attach(registry)
    revoked = registry.revoke(epishu_id="ep-1")
    assert revoked.status == "revoked"
    assert registry.epoch_store.current_epoch("ep-1") == 2
    with pytest.raises(BindingRevoked) as exc:
        _attach(registry)
    assert exc.value.code == "revoked"
    assert registry.get("ep-1").incarnation_id == first.incarnation_id


def test_heartbeat_after_revoke_is_not_active(registry: BindingRegistry) -> None:
    first = _attach(registry)
    registry.revoke(epishu_id="ep-1")
    with pytest.raises(BindError) as exc:
        registry.heartbeat(
            epishu_id="ep-1", incarnation_id=first.incarnation_id, epoch=2
        )
    assert exc.value.code == "not_active"


# --- lease / TTL --------------------------------------------------------


def test_expire_auto_sleeps_on_missing_heartbeat(
    tmp_path: Path, clock: FakeClock
) -> None:
    registry = BindingRegistry(tmp_path, clock=clock, lease_ttl_s=1.0, lease_misses=3)
    _attach(registry)
    clock.advance(3.5)
    expired = registry.expire()
    assert [item.epishu_id for item in expired] == ["ep-1"]
    assert registry.get("ep-1").status == "sleep"


def test_expire_keeps_fresh_binding(tmp_path: Path, clock: FakeClock) -> None:
    registry = BindingRegistry(tmp_path, clock=clock, lease_ttl_s=1.0, lease_misses=3)
    first = _attach(registry)
    clock.advance(2.0)
    registry.heartbeat(epishu_id="ep-1", incarnation_id=first.incarnation_id, epoch=1)
    clock.advance(2.0)
    assert registry.expire() == []
    assert registry.get("ep-1").status == "active"


# --- чтение/фильтры, повреждение, сериализация -------------------------


def test_bindings_filter_and_get(registry: BindingRegistry) -> None:
    _attach(registry)
    _attach(registry, epishu_id="ep-2", awilu_slug="nabu", host="host-c")
    assert [item.epishu_id for item in registry.bindings()] == ["ep-1", "ep-2"]
    assert [item.epishu_id for item in registry.bindings(awilu_slug="nabu")] == [
        "ep-2"
    ]
    first = registry.detach(
        epishu_id="ep-1", incarnation_id=registry.get("ep-1").incarnation_id
    )
    assert first.status == "sleep"
    assert [item.epishu_id for item in registry.bindings(status="active")] == [
        "ep-2"
    ]


def test_corrupt_registry_file(registry: BindingRegistry, tmp_path: Path) -> None:
    base = tmp_path / "state" / "installation"
    base.mkdir(parents=True, exist_ok=True)
    (base / "harness-bindings.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(BindError) as exc:
        registry.get("ep-1")
    assert exc.value.code == "corrupt"


def test_concurrent_attach_same_zi_serialized(
    registry: BindingRegistry,
) -> None:
    """Сериализация attach по zi: ровно один из двух побеждает."""
    results: list[object] = []
    barrier = threading.Barrier(2)

    def worker(epishu: str) -> None:
        barrier.wait()
        try:
            results.append(_attach(registry, epishu_id=epishu))
        except SecondAttach as exc:
            results.append(exc)

    threads = [
        threading.Thread(target=worker, args=(name,)) for name in ("ep-1", "ep-2")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 2
    winners = [item for item in results if not isinstance(item, SecondAttach)]
    losers = [item for item in results if isinstance(item, SecondAttach)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert len(registry.bindings(status="active")) == 1
