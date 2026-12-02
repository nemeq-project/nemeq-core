"""Pure mapping of reconcile actions to controller API calls (T3.1b1)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol

from .reconcile import Action, ReconcilePlan, Reject, UpdateStatus


class StatusClient(Protocol):
    def set_observed(self, name: str, status: dict[str, Any], *,
                     observed_generation: int) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ApplyResult:
    applied: tuple[str, ...]
    deferred: tuple[Action, ...]


def apply_plan(name: str, plan: ReconcilePlan, client: StatusClient) -> ApplyResult:
    """Apply status actions; return filesystem actions for the executor.

    No side effects other than ``set_observed``; layout/materialization are
    deferred by design.
    """
    applied: list[str] = []
    deferred: list[Action] = []
    for action in plan.actions:
        if isinstance(action, UpdateStatus):
            status = asdict(action.status)
            client.set_observed(name, status,
                                observed_generation=action.status.observed_generation)
            applied.append("UpdateStatus")
        elif isinstance(action, Reject):
            continue
        else:
            deferred.append(action)
    return ApplyResult(tuple(applied), tuple(deferred))
