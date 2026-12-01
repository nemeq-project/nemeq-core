# Staging lock: shared by API install and staging GC/remove

**Solution chosen:** the package staging area is guarded by one filesystem
lock, and **both sides** take it:

1. `apiserver` takes `staging_lock(NEMEQ_STAGING_ROOT)` around every Epishu
   create/update/status/delete — the operation that makes a package digest
   referenced.  This is server-side, not a CLI-only lock.
2. `nqctl staging remove/gc` takes the same lock across the complete Epishu
   snapshot (all pages) and the filesystem deletion.
3. `massaru` staging mutations (`stage_package`, `apply_install`) take the same
   lock; `apply_install(..., commit=...)` runs the state write inside it.

Without the API side, an `nqctl apply` could create a new reference after the
GC/remove snapshot and before `_rmtree`.  The lock file is
`<NEMEQ_STAGING_ROOT>/.staging.lock`; API and CLI must use the same
`NEMEQ_STAGING_ROOT`, run on the same host, and share a UID/group that can open
the lock.  There is no built-in default: both processes must be configured
with the same env value, otherwise the CLI refuses (`StagingRootMismatch`).

Completeness rules:
- Epishu list is read page-by-page; only an empty `metadata.continue` is
  accepted as complete.
- GC requires a non-empty `--keep` that covers the complete used-digest set;
  an incomplete keep is `GCKeepIncomplete` and removes nothing.
- `remove` requires the complete install-reference snapshot; one `--epishu`
  is not enough.
- `list_staged` takes the digest from the directory name; a mismatching
  `meta.json` is skipped and never followed by GC.

Operator override: `nqctl staging remove --force` skips the reference check
and is explicitly marked `forced: true`; it is not a state check.
