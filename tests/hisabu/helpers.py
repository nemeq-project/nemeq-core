"""Общие данные для тестов Hisabu."""

from __future__ import annotations

from hisabu import Hisabu, Policies, Quota, Scope

DAY = 1_800_000_000.0
INSTALLATION = Scope("installation", "inst")
SUBSYSTEM = Scope("subsystem", "idu")
AGENT = Scope("agent", "vera")
OTHER_AGENT = Scope("agent", "other")
INCARNATION = Scope("incarnation", "inc-1")
CHAIN = (INSTALLATION, SUBSYSTEM, AGENT, INCARNATION)
SHORT_CHAIN = (INSTALLATION, AGENT)


class Clock:
    def __init__(self, now: float = DAY) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def make_policies(
    chain: tuple[Scope, ...] = CHAIN,
    *,
    tokens_day: int | None = 1000,
    requests_day: int | None = 50,
    tokens_call: int | None = 500,
    overrides: dict[Scope, Quota] | None = None,
) -> Policies:
    quotas = {
        scope: Quota(
            max_tokens_per_day=tokens_day,
            max_requests_per_day=requests_day,
            max_tokens_per_call=tokens_call,
        )
        for scope in chain
    }
    if overrides:
        quotas.update(overrides)
    return Policies(quotas)


def make_hisabu(
    tmp_path,
    *,
    clock: Clock,
    policies: Policies | None = None,
    policy_version: str = "v1",
    **kwargs,
) -> Hisabu:
    if policies is None:
        policies = make_policies()
    return Hisabu(
        tmp_path / "hisabu.sqlite",
        policies=policies,
        policy_version=policy_version,
        clock=clock,
        **kwargs,
    )
