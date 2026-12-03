"""T3.1b1: pure apply actions."""

from __future__ import annotations

from massaru.api_types import EpishuStatus
from massaru.apply import apply_plan
from massaru.reconcile import EnsureLayout, ReconcilePlan, Reject, UpdateStatus


class Client:
    def __init__(self):
        self.calls = []

    def set_observed(self, epishu, *, phase, observed_generation, epoch, resource_version):
        self.calls.append((epishu, phase, observed_generation, epoch, resource_version))
        return {}


def test_apply_status_only() -> None:
    status = EpishuStatus(phase="Ready", observed_generation=7)
    plan = ReconcilePlan(actions=(UpdateStatus(status),), status=status)
    client = Client()
    result = apply_plan("golem", plan, client)
    assert result.applied == ("UpdateStatus",)
    assert result.deferred == ()
    assert client.calls[0] == ("golem", "Ready", 7, 0, 0)


def test_apply_defers_layout_and_skips_reject() -> None:
    status = EpishuStatus(phase="Reconciling")
    layout = EnsureLayout(name="golem", path="/x")
    plan = ReconcilePlan(
        actions=(layout, Reject(code="E", message="bad")), status=status,
    )
    client = Client()
    result = apply_plan("golem", plan, client)
    assert result.applied == ()
    assert result.deferred == (layout,)
    assert client.calls == []
