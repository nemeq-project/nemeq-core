"""Модели Hisabu: scope-иерархия, квоты, usage, политики."""

from __future__ import annotations

import math

import pytest

from hisabu import (
    MAX_INT,
    InvalidConfig,
    InvalidUsage,
    Policies,
    Quota,
    Scope,
    Usage,
    decode_scope_chain,
    encode_scope_chain,
    validate_scope_chain,
)
from tests.hisabu.helpers import (
    AGENT,
    CHAIN,
    INCARNATION,
    INSTALLATION,
    OTHER_AGENT,
    SUBSYSTEM,
)


def test_scope_roundtrip_and_validation():
    scope = Scope("agent", "vera")
    assert scope.to_pair() == ["agent", "vera"]
    assert Scope.from_pair(scope.to_pair()) == scope
    assert scope.kind == "agent" and scope.id == "vera"
    with pytest.raises(InvalidConfig):
        Scope("unknown", "x")
    with pytest.raises(InvalidConfig):
        Scope("agent", "")
    with pytest.raises(InvalidConfig):
        Scope("agent", "a" * 257)
    with pytest.raises(InvalidConfig):
        Scope("agent", "bad\nid")
    with pytest.raises(InvalidConfig):
        Scope.from_pair(["agent"])


def test_scope_chain_order_and_encoding():
    assert validate_scope_chain(CHAIN) == CHAIN
    sub = (INSTALLATION, AGENT)
    assert validate_scope_chain(list(sub)) == sub
    encoded = encode_scope_chain(CHAIN)
    assert encoded == (
        '[["installation","inst"],["subsystem","idu"],'
        '["agent","vera"],["incarnation","inc-1"]]'
    )
    assert decode_scope_chain(encoded) == CHAIN

    for bad in (
        (),
        (SUBSYSTEM, AGENT),
        (INSTALLATION, INCARNATION, AGENT),
        (INSTALLATION, INSTALLATION),
        [INSTALLATION, "agent"],
        [(INSTALLATION, "inst")],
    ):
        with pytest.raises(InvalidConfig):
            validate_scope_chain(bad)

    for bad_text in ("not-json", "{}", "[]", '[["agent","vera"]]', '[["agent"]]'):
        with pytest.raises(InvalidConfig):
            decode_scope_chain(bad_text)
    with pytest.raises(InvalidConfig):
        encode_scope_chain(("not-a-scope",))  # type: ignore[arg-type]


def test_quota_null_vs_zero_and_validation():
    zero = Quota(max_tokens_per_day=0, max_requests_per_day=0, max_tokens_per_call=0)
    assert zero.max_tokens_per_day == 0
    unlimited = Quota()
    assert unlimited.max_tokens_per_day is None
    for kwargs in (
        {"max_tokens_per_day": -1},
        {"max_requests_per_day": True},
        {"max_tokens_per_call": 1.5},
        {"max_tokens_per_day": MAX_INT + 1},
    ):
        with pytest.raises(InvalidConfig):
            Quota(**kwargs)


def test_policies_mapping_and_validation():
    policies = Policies({INSTALLATION: Quota(), AGENT: Quota(max_tokens_per_day=1)})
    assert policies.get(AGENT).max_tokens_per_day == 1
    assert policies.get(OTHER_AGENT) is None
    assert AGENT in policies
    assert len(policies) == 2
    assert dict(policies.items())[INSTALLATION].max_tokens_per_day is None
    assert sorted(scope.kind for scope in policies) == ["agent", "installation"]
    with pytest.raises(InvalidConfig):
        Policies({INSTALLATION: "not-quota"})  # type: ignore[dict-item]
    with pytest.raises(InvalidConfig):
        Policies({"installation": Quota()})  # type: ignore[dict-item]
    with pytest.raises(InvalidConfig):
        Policies([])  # type: ignore[arg-type]


def test_usage_total_and_roundtrip():
    usage = Usage(
        prompt_tokens=10,
        completion_tokens=5,
        reasoning_tokens=2,
        cached_tokens=7,
        cost=0.25,
        currency="RUB",
    )
    assert usage.total_tokens == 17  # cached не входит в total
    assert usage.to_dict()["total_tokens"] == 17
    assert usage.to_dict()["cached_tokens"] == 7
    assert Usage.from_dict(usage.to_dict()) == usage
    cached_only = Usage(cached_tokens=40)
    assert cached_only.total_tokens == 0


def test_usage_validation_rejects_negative_nan_and_bool():
    for kwargs in (
        {"prompt_tokens": -1},
        {"completion_tokens": True},
        {"reasoning_tokens": 1.5},
        {"cached_tokens": MAX_INT + 1},
        {"cost": -1},
        {"cost": math.nan},
        {"cost": math.inf},
        {"currency": 1},
        {"currency": "R\nB"},
    ):
        with pytest.raises(InvalidUsage):
            Usage(**kwargs)
    with pytest.raises(InvalidUsage):
        Usage(prompt_tokens=MAX_INT, completion_tokens=1)
    with pytest.raises(InvalidUsage):
        Usage.from_dict([])  # type: ignore[arg-type]
