#!/usr/bin/env python3
"""Mutation run for the v1 massaru skeleton + lifecycle (#105).

The v1 slice is read-only; these mutants prove that the skeleton tests can
fail on the promises that matter now: path safety, no-write list, no-write
stubs, and the 02b layout key set.  M19-M21 cover the #105 lifecycle:
digest-pin enforcement, duplicate-install conflict, and the wait_down
guard (pid dead AND cgroup empty).  M22-M24 cover the #109 v0.4 slice:
sleep state transition, WAL commit record, and request_id dedupe.
M25-M28 cover the #111 core3c slice: jsonl fsync, claim duplicate check,
trace write, and WAL-replay checksum verification.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PYTHON = sys.executable

MUTANTS: list[dict[str, str]] = [
    {
        "id": "M1",
        "name": "safe_epishu_id_accepts_traversal",
        "file": "massaru/layout.py",
        "test": "TestSafeEpishuId",
        "old": """    if not isinstance(epishu_id, str) or not _SAFE_ID.fullmatch(epishu_id):
        raise ValueError("invalid epishu_id")
    if epishu_id in {".", ".."}:
        raise ValueError("invalid epishu_id")
    return epishu_id""",
        "new": """    return epishu_id""",
    },
    {
        "id": "M2",
        "name": "list_creates_state_root",
        "file": "massaru/store.py",
        "test": "test_list_missing_root_does_not_create_state",
        "old": """    root = epishu_root(state_root)
    if not root.is_dir():
        return []""",
        "new": """    root = epishu_root(state_root)
    root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        return []""",
    },
    {
        "id": "M3",
        "name": "lifecycle_stub_writes_state",
        "file": "massaru/cli.py",
        "test": "test_lifecycle_stub_no_side_effects",
        "old": """    if args.command in LIFECYCLE_COMMANDS:
        emit(""",
        "new": """    if args.command in LIFECYCLE_COMMANDS:
        state_root.mkdir(parents=True, exist_ok=True)
        emit(""",
    },
    {
        "id": "M4",
        "name": "layout_omits_wal",
        "file": "massaru/layout.py",
        "test": "test_layout_paths_keys",
        "old": """    "wal",
    "atoms",""",
        "new": """    "atoms",""",
    },
    {
        "id": "M5",
        "name": "reconcile_ignores_digest_mismatch",
        "file": "massaru/reconcile.py",
        "test": "test_digest_mismatch_rejects_without_layout",
        "old": """            observation.actual_digest is None
            or observation.actual_digest != observation.expected_digest""",
        "new": """            observation.actual_digest is None
            or False""",
    },
    {
        "id": "M6",
        "name": "bind_model_mutates_input_spec",
        "file": "massaru/reconcile.py",
        "test": "test_bind_model_is_pure_spec_update",
        "old": """    return replace(spec, model=model)""",
        "new": """    spec.model = model
    return spec""",
    },
    {
        "id": "M7",
        "name": "reconcile_allows_writable_epishu",
        "file": "massaru/reconcile.py",
        "test": "test_read_only_and_kind_guards",
        "old": """    if spec.read_only is not True:""",
        "new": """    if False:""",
    },
    {
        "id": "M8",
        "name": "store_skips_cas",
        "file": "massaru/store.py",
        "test": "test_cas_conflict",
        "old": """                if not _rv_matches(request.expected_rev, current_rv, current):""",
        "new": """                if False:""",
    },
    {
        "id": "M9",
        "name": "store_skips_prev_check",
        "file": "massaru/store.py",
        "test": "test_corrupt_prev_chain_fails",
        "old": """            if prev != expected_hash:
                report.errors.append(f"prev mismatch at rev {rev}")
                break""",
        "new": """            if False:
                report.errors.append(f"prev mismatch at rev {rev}")
                break""",
    },
    {
        "id": "M10",
        "name": "store_allows_duplicate_rev",
        "file": "massaru/store.py",
        "test": "test_duplicate_rev_fails",
        "old": """            if rev != expected_rev:
                report.errors.append(
                    f"rev mismatch: expected {expected_rev}, got {rev}"
                )
                break""",
        "new": """            if False:
                report.errors.append(
                    f"rev mismatch: expected {expected_rev}, got {rev}"
                )
                break""",
    },
    {
        "id": "M11",
        "name": "store_skips_hash_check",
        "file": "massaru/store.py",
        "test": "test_hash_covers_actor_ts_request_id",
        "old": """                if digest != _record_hash(record):
                    report.errors.append(f"hash mismatch at rev {rev}")
                    break""",
        "new": """                if False:
                    report.errors.append(f"hash mismatch at rev {rev}")
                    break""",
    },
    {
        "id": "M12",
        "name": "store_skips_fsync",
        "file": "massaru/store.py",
        "test": "test_fsync_is_called_before_ack",
        "old": """            for line in lines:
                handle.write(line)
            handle.flush()
            self._fsync_fd(handle.fileno())""",
        "new": """            for line in lines:
                handle.write(line)
            handle.flush()""",
    },
    {
        "id": "M13",
        "name": "store_does_not_update_meta",
        "file": "massaru/store.py",
        "test": "test_restart_and_meta",
        "old": """                self._write_meta()
                self._materialize(keys, state)
                self._maybe_anchor(rev, last_hash)""",
        "new": """                self._materialize(keys, state)
                self._maybe_anchor(rev, last_hash)""",
    },
    {
        "id": "M14",
        "name": "store_skips_anchor_check",
        "file": "massaru/store.py",
        "test": "test_anchor_truncation_fails",
        "old": """                    if anchor_rev > report.rev:
                        raise StoreCorrupt("journal truncated below anchor")""",
        "new": """                    if False:
                        raise StoreCorrupt("journal truncated below anchor")""",
    },
    {
        "id": "M15",
        "name": "store_disables_watch_410",
        "file": "massaru/store.py",
        "test": "test_100_watchers_and_bounded_410",
        "old": """            if len(subscriber.queue) >= self.watch_buffer:""",
        "new": """            if False:""",
    },
    {
        "id": "M16",
        "name": "store_disables_value_limit",
        "file": "massaru/store.py",
        "test": "test_value_and_line_limits",
        "old": """        if len(_jcs(normalized)) > MAX_VALUE_BYTES:
            raise PayloadTooLarge("value exceeds 1 MiB")""",
        "new": """        if False:
            raise PayloadTooLarge("value exceeds 1 MiB")""",
    },
    {
        "id": "M17",
        "name": "store_fail_stop_does_not_truncate",
        "file": "massaru/store.py",
        "test": "test_fail_stop_enospc_and_eio",
        "old": """            with segment.open("r+b") as handle:
                handle.truncate(batch_start)
                handle.flush()
                self._fsync_fd(handle.fileno())""",
        "new": """            with segment.open("r+b") as handle:
                handle.flush()""",
    },
    {
        "id": "M18",
        "name": "store_ignores_uncommitted_batch",
        "file": "massaru/store.py",
        "test": "test_uncommitted_batch_is_truncated_on_start",
        "old": """    if not report.errors and pending:""",
        "new": """    if False and not report.errors and pending:""",
    },
    {
        "id": "M19",
        "name": "install_ignores_digest_mismatch",
        "file": "massaru/lifecycle.py",
        "test": "test_install_digest_mismatch_unprocessable",
        "old": """        raise LifecycleError(EXIT_UNPROCESSABLE, str(exc), code="BadZiImage") from exc""",
        "new": """        raise LifecycleError(EXIT_OK, str(exc), code="BadZiImage") from exc""",
    },
    {
        "id": "M20",
        "name": "install_ignores_duplicate",
        "file": "massaru/lifecycle.py",
        "test": "test_install_duplicate_conflict",
        "old": """    if instance_file(state_root, name).is_file():""",
        "new": """    if False:""",
    },
    {
        "id": "M21",
        "name": "wait_down_ignores_cgroup",
        "file": "massaru/lifecycle.py",
        "test": "test_wait_down_guard_pid_dead_but_cgroup_not_empty",
        "old": """        if _cgroup_empty(cg) and not _pid_alive(pid):""",
        "new": """        if not _pid_alive(pid):""",
    },
    {
        "id": "M22",
        "name": "sleep_no_state_transition",
        "file": "massaru/lifecycle.py",
        "test": "test_sleep_commit_stop_chain",
        "old": """    instance[_STATE_KEY] = "sleeping\"""",
        "new": """    instance[_STATE_KEY] = "running\"""",
    },
    {
        "id": "M23",
        "name": "commit_no_wal_record",
        "file": "massaru/lifecycle.py",
        "test": "test_commit_idempotent_request_id",
        "old": """    with path.open("a", encoding="utf-8") as handle:
        handle.write(record + "\\n")
        handle.flush()
        os.fsync(handle.fileno())""",
        "new": """    if record:
        pass""",
    },
    {
        "id": "M24",
        "name": "dedupe_ignored",
        "file": "massaru/lifecycle.py",
        "test": "test_commit_idempotent_request_id",
        "old": """    _require_instance(state_root, epishu_id)
    if request_id:""",
        "new": """    _require_instance(state_root, epishu_id)
    if False:""",
    },
    # core#3c (02b): claims/settlement/traces/WAL-replay.
    {
        "id": "M25",
        "name": "jsonl_append_no_fsync",
        "file": "massaru/lifecycle.py",
        "test": "test_claim_fsync_before_ack",
        "old": """        handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\\n")
        handle.flush()
        os.fsync(handle.fileno())""",
        "new": """        handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\\n")
        handle.flush()""",
    },
    {
        "id": "M26",
        "name": "claim_duplicate_check_skipped",
        "file": "massaru/lifecycle.py",
        "test": "test_claim_duplicate_conflict",
        "old": """        if held:""",
        "new": """        if False:""",
    },
    {
        "id": "M27",
        "name": "trace_not_written",
        "file": "massaru/lifecycle.py",
        "test": "test_trace_written_without_secrets",
        "old": """    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\\n")""",
        "new": """    path.parent.mkdir(parents=True, exist_ok=True)
    if payload:
        return payload
    with path.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\\n")""",
    },
    {
        "id": "M28",
        "name": "replay_skips_checksum",
        "file": "massaru/lifecycle.py",
        "test": "test_wal_replay_corrupt_record_rejected",
        "old": """            if checksum != record.get("checksum"):""",
        "new": """            if False:""",
    },

    {
        "id": "M29",
        "name": "egress_no_lease_conflict",
        "file": "massaru/egress.py",
        "test": "test_lease_conflict_and_release",
        "old": """            if held is not None:
                _, lease = held
                raise Conflict(""",
        "new": """            if False:
                _, lease = held
                raise Conflict(""",
    },
    {
        "id": "M30",
        "name": "egress_no_reservation_rollback",
        "file": "massaru/egress.py",
        "test": "test_reservation_quota_and_cancel",
        "old": '''            reservation.status = "cancelled"''',
        "new": '''            reservation.status = "reserved"''',
    },
    {
        "id": "M31",
        "name": "egress_no_epoch_check",
        "file": "massaru/egress.py",
        "test": "test_stale_epoch_rejected",
        "old": """        if int(epoch) != self.current_epoch:
            raise StaleEpoch(
                f"stale epoch {epoch}: current {self.current_epoch}")""",
        "new": """        return""",
    },
    {
        "id": "M32",
        "name": "egress_ledger_with_text",
        "file": "massaru/egress.py",
        "test": "test_commit_ledger_and_dedupe",
        "old": """        return {"effect_id": self.effect, "ts": self.ts, "awilu": self.awilu,""",
        "new": """        return {"prompt_text": "", "effect_id": self.effect, "ts": self.ts,
                "awilu": self.awilu,""",
    },
]


def _run_pytest(
    root: Path, test: str | None = None
) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    command = [
        PYTHON,
        "-m",
        "pytest",
        "tests/v1",
        "-q",
        "-p",
        "no:cacheprovider",
    ]
    if test is not None:
        command.extend(["-k", test])
    return subprocess.run(
        command,
        cwd=root,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )


def _apply(path: Path, old: str, new: str) -> None:
    source = path.read_text(encoding="utf-8")
    occurrences = source.count(old)
    if occurrences != 1:
        raise RuntimeError(f"patch matched {occurrences} times, expected 1")
    path.write_text(source.replace(old, new), encoding="utf-8")


def main() -> int:
    print("baseline: unmutated v1 suite")
    baseline = _run_pytest(ROOT)
    if baseline.returncode != 0:
        print(baseline.stdout)
        print("BASELINE FAILED")
        return 1
    print("baseline: OK\n")

    missed: list[dict[str, str]] = []
    for mutant in MUTANTS:
        label = f"{mutant['id']} {mutant['name']}"
        with tempfile.TemporaryDirectory(prefix="nemeq-v1-mutant-") as tmp:
            root = Path(tmp)
            shutil.copytree(
                ROOT / "massaru",
                root / "massaru",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            shutil.copytree(
                ROOT / "tests",
                root / "tests",
                ignore=shutil.ignore_patterns(
                    "__pycache__", "*.pyc", ".pytest_cache"
                ),
            )
            # tests/v1 импортируют tools/ (mutation_run_t2, one_million);
            # без него — ошибка коллекции и ложный «caught» (rc=2).
            shutil.copytree(
                ROOT / "tools",
                root / "tools",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            try:
                _apply(root / mutant["file"], mutant["old"], mutant["new"])
            except RuntimeError as exc:
                print(f"[PATCH-ERROR] {label}: {exc}")
                missed.append(mutant)
                continue

            try:
                completed = _run_pytest(root, mutant["test"])
            except subprocess.TimeoutExpired:
                print(f"[MISSED]   {label}: pytest timed out")
                missed.append(mutant)
                continue

        caught = completed.returncode != 0
        match = re.search(
            r"FAILED\s+\S*test_[^:]*\.py::(\S+)",
            completed.stdout,
        )
        witness = match.group(1) if match else (
            "pytest rc=" + str(completed.returncode)
        )
        if caught:
            print(f"[CAUGHT]   {label} -> {witness}")
        else:
            print(f"[MISSED]   {label}: suite stayed green")
            missed.append(mutant)

    print(f"\ncaught {len(MUTANTS) - len(missed)}/{len(MUTANTS)} mutants")
    if missed:
        for mutant in missed:
            print(f"  missed {mutant['id']} {mutant['name']}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
