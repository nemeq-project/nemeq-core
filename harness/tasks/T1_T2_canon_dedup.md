# T1/T2 awilu canon: dedup task

**Decision:** canonical implementation is **`nemeq-core/massaru/awilu_package.py`** (JCS RFC 8785 numbers/UTF-16 keys, manifest validation, safe scan, digest `nemeq-awilu-v1`, `load_package`, `materialize_package`). It is already used by `nqctl apply --digest` and tested against `massaru.staging`.

**Delete after PR #34 merge:**
- `nemeq-harness/nemeq_harness/packaging_core.py`
- `nemeq-harness/nemeq_harness/manifest.py`
- `nemeq-harness/nemeq_harness/scan.py`
- `nemeq-harness/nemeq_harness/loader.py`
- duplicate tests for the copied canon (`test_packaging_core.py`, `test_manifest.py`, `test_scan.py`, `test_loader.py`) after replacing with integration tests that import the core module.

**Replacement PR:** `nemeq-harness` `refactor: import awilu canon from massaru`:
- remove the four modules and duplicated tests;
- import `FileEntry`, `package_digest`, `load_package`, `materialize_package` from `massaru.awilu_package`;
- keep a thin compatibility module only if a harness-only consumer cannot add core to `PYTHONPATH` (prefer direct import);
- run `pytest`, lint, mutation suite.

**Dependency:** core PR #34 (canonical module + `materialize_package` + T1/T2 connection test) must be merged first. This task doc is the follow-up; it does not change T1 readiness.
