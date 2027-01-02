# Changelog

## [Unreleased]

### Added

- **N-32 P0 (#160): лёгкий `/healthz` без полного скана.** `Store.health_status()` отдаёт
  `rev`/`last_hash`/`fsck` из памяти; `apiserver/health.py` читает живой снимок Store или
  только `meta.json` (startup-fallback), не вызывая `scan_store`/`store_fsck.verify`;
  `/healthz` и стартовый `identity_snapshot` переведены на scan-free путь, полный fsck
  остаётся `Store.fsck()`/`store_fsck.verify()`. Не-блокеры Веды: `store_state`
  (`clean|read-only|unavailable`) + `read_only`, `fsck` помечен legacy (не проверка
  целостности), `identity.json` кэшируется (instance.toml перечитывается), meta-путь
  задокументирован как startup-only fallback, §9.3 обновлён. Тесты:
  `tests/p0/test_health_light.py` + `tests/p0/test_healthz_http_light.py`,
  вместе с существующими health-тестами 52 passed; full 1588 passed / 32 skipped,
  2 baseline-падения multiprocessing на чистом `901522b`.
- **G16-R6 (#322): admin surface + kill switch.** `egress/admin.py` (roles from JSON,
  `group.put`/`assign`/`unassign`/`policy.show`/`status`/`audit.list`/`kill_switch.on|off`,
  CLI `python3 -m egress.admin`, actor from OS uid), `egress/admin_uds.py` (UDS `/v1/admin/call`,
  principal from `SO_PEERCRED`, `actor` field rejected + audited, server entry point
  `python3 -m egress.admin_uds`), `egress/killswitch.py` (durable fail-closed
  state + audit), `EgressFetcher.kill_switch` watcher / `cancel_active()` (shutdown+close; in-flight
  fetches cancelled from another process, new requests denied before qatum/fetch), 14 tests + 9 mutants
  (`tools/mutation_run_g16r6.py`).
- **G16-V1 (#323): red-team egress gateway.** `tests/egress/test_redteam_g16v1.py` — 20 tests for
  8 attacks (network bypass, allow→private redirect, DNS rebinding, qatum replay, revoked
  incarnation, unavailable policy store, kill switch after gateway restart, query/secret
  exfiltration into journals); report `docs/roadmap/G16_V1_REPORT.md` + live R1 artifacts;
  6 mutants (`tools/mutation_run_g16v1.py`, killed 6/6). `EgressGate.admit`: unavailable policy
  store now yields HTTP 503 instead of 403 (fail-closed, operation error).

## [0.1.0] - 2026-11-14

### Added

- **Kernel (Wave 1).** `kernel/libbu.py`: six primitives — session loop,
  context RAM, dispatch, capability check, spawn/reap, supervise; standard
  library only. Codes 10–19, invariants I-1…I-5, deterministic behaviour.
- **Runtime agents (Wave 2).** `agents/init.py`, `agents/reu.py`,
  `agents/adannu.py`, `agents/capd.py`, manifest `riksu.toml`. Composition via
  subprocess (no shell), JSON on stdout, restart of a killed agent ≤ 5 s.
- **Tests and mutation harness.** 48 + 1 kernel tests (97.3 % line coverage,
  32 mutants) and 14 agent tests (87.9 % coverage, 5 mutants).
- **SDD v1.3.1** for Libbu: closed contract for the calling subject,
  capability mapping, timeout mechanism, token accounting, session identity.

### Notes

- `test_supervise_history` is container-only: it requires a PID namespace
  (`unshare --user --pid --fork`) because `NotSupervisor` is raised outside
  PID 1 by contract.
