# T3.1 + T4.2 — Дедал

## T4.2 — lease (PR-1)
Файлы: `apiserver/leases.py`, `apiserver/handlers.py`, `massaru/lease.py` (или `massaru/staging.py` рядом), tests.
Контракт: §11.4, APP §4.
- session lease: `run → sleep/stop`; message lease: `send → TTL 300`; поля `{actor, subject_key, epishu, session_id, epoch, runtime_generation, package_revision, expiry, request_id}`.
- Ed25519: controller подписывает, worker проверяет публичным; PoP-сообщение подписано `subject_key`.
- replay по durable `request_id`; истёкший/чужой lease → отказ; fail-closed.
- API: issue/check/revoke; storage apiserver; CAS; revoke на sleep/stop.
Критерии: expiry, replay, wrong epishu, revoke-race, store-down, TTL boundary; F7. Мутанты: no expiry, no epishu, transfer, no revoke, no signature.
PR: `feat/t4.2-lease`, base main.

## T3.1 — reconcile/state machine (PR-2)
Файлы: `massaru/reconcile.py`, `massaru/runtime_state.py`, `apiserver/handlers.py` (status internal), tests.
Контракт: §11.1/§11.2/§11.15, APP §4.
- enum/transition table incl. `Fencing/Unknown`; one active per epishu; idempotency `(epishu,runtime_generation)`.
- sleep: deny turn → safe point → committed checkpoint → durable epoch bump → revoke lease → stop → wait_down/cgroup empty.
- wake: epoch/generation bump, checksum+epoch resume; stale worker reject; retry/backoff; reboot/crash recovery.
- phase не через публичный status API; controller internal path.
Критерии: table transitions; concurrent reconcile; F1/F3/F4/F6; no orphan; mutants (no idempotency, no fence, reorder sleep, ignore wait_down, two active).
PR: `feat/t3.1-reconcile`, base main; uses T4.2 lease; can use in-memory stub until merge.
