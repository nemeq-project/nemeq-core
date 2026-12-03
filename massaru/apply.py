"""Pure mapping of reconcile actions to controller API calls (T3.1b1)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol

from .reconcile import Action, ReconcilePlan, Reject, UpdateStatus


class StatusClient(Protocol):
    def set_observed(self, epishu: str, *, phase: str,
                     observed_generation: int, epoch: int,
                     resource_version: int) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ApplyResult:
    applied: tuple[str, ...]
    deferred: tuple[Action, ...]


def apply_plan(name: str, plan: ReconcilePlan, client: StatusClient, *,
               epoch: int = 0, resource_version: int = 0) -> ApplyResult:
    """Apply status actions; return filesystem actions for the executor.

    No side effects other than ``set_observed``; layout/materialization are
    deferred by design.
    """
    applied: list[str] = []
    deferred: list[Action] = []
    for action in plan.actions:
        if isinstance(action, UpdateStatus):
            status = asdict(action.status)
            client.set_observed(
                name, phase=status["phase"],
                observed_generation=action.status.observed_generation,
                epoch=epoch, resource_version=resource_version,
            )
            applied.append("UpdateStatus")
        elif isinstance(action, Reject):
            continue
        else:
            deferred.append(action)
    return ApplyResult(tuple(applied), tuple(deferred))
