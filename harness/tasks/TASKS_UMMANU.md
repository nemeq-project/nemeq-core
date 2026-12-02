# T5.1 + T4.3 — Умману

## T5.1 — worker + stub LLM + checkpoint
Файлы: `nemeq-harness/src/nemeq_harness/worker.py`, `session_host_bridge.py`, `tests/test_worker.py`.
Контракт: §11.2/§11.3/§11.5; APP §3.3–3.5.
- worker bootstrap: materialization по digest, envelope/lease verify (stub lease), session-host resume; no model keys.
- turn: `step_id/turn_id/payload_hash`, stub `llm_fn(messages, tools)`, tool ABI, qatum, response.
- checkpoint: format/checksum/commit_seq, durable write, restore; ack/outbox; F1.
- tools: memory.recall/remember via stub runtime; effect intent/status/commit minimal.
Критерии: one turn with stub; checkpoint/fsync; wake resume; duplicate send; kill after checkpoint; mutants (no turn_id, no checksum, checkpoint after ack, no qatum).
PR: `feat/t5.1-worker-stub`, base main; no real gateway/Idu.

## T4.3 — enforcement (после T5.1)
Файлы: `worker.py`, `tests/test_enforcement.py`.
- typed errors; oversized input before model; deadline/cancel; stale epoch; capability; budget/restart limits.
Критерии: oversized, timeout, stale, capability; mutants per check.
