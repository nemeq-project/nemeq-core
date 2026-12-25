# Changelog

## [Unreleased]

### Added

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
