# Massaru state machine (T3.1b/c)

Источник истины — Epishu `status.phase`; controller меняет его только через MCP data-plane (`claim/set_observed`), не REST и не store.put.

| From | To | Trigger | Guard | Action | Observable |
|---|---|---|---|---|---|
| — | Pending | create/watch | spec valid | claim | object exists |
| Pending | Ready | install/materialize OK | digest+pkg revision match | set_observed Ready | layout/materialized |
| Ready | Active | run / lease.issue | lease valid; one active per (kalam,epishu) | start worker/session | pid/unit active |
| Active | Sleeping | sleep | safe point + checkpoint committed | drain, checkpoint, epoch+1, revoke lease, stop, wait_down | unit inactive, cgroup empty |
| Sleeping | Active | wake | epoch/generation match; checkpoint checksum valid | materialize/resume, new generation | pid/unit active |
| Ready | Stopping | stop before first run | no active runtime | set_observed Stopping | stopping |
| Active/Sleeping | Stopping | stop / fatal | — | drain/stop, wait_down | stopping |
| Stopping | Stopped | wait_down | pid dead AND cgroup empty AND unit inactive | set_observed Stopped | socket/unit gone |
| Active | Fencing | lease/epoch conflict | — | stop, revoke lease | fencing |
| Fencing | Stopped | wait_down | same as Stopping | set_observed Stopped | clean |
| Any | Failed | unrecoverable | — | set_observed Failed | condition |
| Failed | Pending | reinstall/retry install | same digest+packageRevision; materialize OK | claim, set_observed Pending | pending |
| Failed | Ready | recheck installed materialization | digest+packageRevision match; layout valid | set_observed Ready | ready |
| Any | Unknown | watch gap/410/timeout | — | full reconcile/relist | resync marker |

## Watch / F15
- watch disconnect or 410 → **Unknown**, then full reconcile (not silent continue).
- replay from last revision; if gap cannot be closed → full list; no lost/duplicate transitions.
- Every transition writes `observed_generation` and epoch; stale generation is rejected.

## Lease
`LeaseVerifier.verify(token, subject, epoch, runtime_generation, package_revision)`; T3.1b uses stub, T4.2 Ed25519 with same protocol. Missing/invalid/stale → Fencing/deny before model.
