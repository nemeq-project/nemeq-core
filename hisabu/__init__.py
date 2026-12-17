"""Hisabu — единый ledger и резерв LLM-квот.

Публичный API:

    from hisabu import (
        Hisabu, Scope, Quota, Policies, Usage,
        QuotaExceeded, PolicyMissing, PolicyStale, ReservationExpired,
        ReservationUnknown, ReservationConflict, DbBusy, InvalidUsage,
        InvalidConfig,
    )

Политики — снапшот apiserver; хранилище — SQLite/WAL, один ledger на
installation. Вызов провайдера не входит в транзакцию.
"""

from .errors import (
    DbBusy,
    HisabuError,
    InvalidConfig,
    InvalidUsage,
    PolicyMissing,
    PolicyStale,
    QuotaExceeded,
    ReservationConflict,
    ReservationExpired,
    ReservationUnknown,
)
from .model import (
    MAX_INT,
    RESERVATION_STATES,
    SCOPE_KINDS,
    Policies,
    Quota,
    Reservation,
    Scope,
    Usage,
    UsageSummary,
    decode_scope_chain,
    encode_scope_chain,
    validate_scope_chain,
)
from .store import Hisabu
from .snapshot import read_policy_snapshot, write_policy_snapshot

__all__ = [
    "DbBusy",
    "Hisabu",
    "HisabuError",
    "InvalidConfig",
    "InvalidUsage",
    "MAX_INT",
    "Policies",
    "PolicyMissing",
    "PolicyStale",
    "Quota",
    "QuotaExceeded",
    "RESERVATION_STATES",
    "Reservation",
    "ReservationConflict",
    "ReservationExpired",
    "ReservationUnknown",
    "SCOPE_KINDS",
    "Scope",
    "Usage",
    "UsageSummary",
    "decode_scope_chain",
    "encode_scope_chain",
    "validate_scope_chain",
    "read_policy_snapshot",
    "write_policy_snapshot",
]
