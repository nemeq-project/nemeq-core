"""Minimal nqctl with ``store fsck|verify|snapshot``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from massaru import store_fsck
from massaru import instance as instance_mod
from massaru import install as install_mod
from massaru import deps as deps_mod
from massaru import unit as unit_mod
from massaru import doctor as doctor_mod
from massaru import staging as staging_mod

from . import commands
from .client import ApiError, Client, load_config, resolve_actor, resolve_url


def build_parser(config: dict | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nqctl")
    parser.add_argument(
        "--store",
        default=None,  # разрешается резолвером (massaru.layout.resolve_all)
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help="apiserver URL (default: from NEMEQ_HOME config, NEMEQ_API_URL)",
    )
    parser.add_argument("--actor", default=None, help="actor for admission")
    sub = parser.add_subparsers(dest="command", required=True)
    store = sub.add_parser("store", help="store maintenance")
    actions = store.add_subparsers(dest="action", required=True)
    fsck = actions.add_parser("fsck", help="validate journal; optional repair")
    fsck.add_argument("--repair", action="store_true")
    fsck.add_argument("--remote", default=None, help="off-host watermark dir")
    verify = actions.add_parser("verify", help="strict journal validation")
    verify.add_argument("--remote", default=None, help="off-host watermark dir")
    actions.add_parser("snapshot", help="take a state snapshot")

    init = sub.add_parser("init", help="initialize Installation/Kalam resources from config dir")
    init.add_argument("--config-dir", default=None,
                      help="config dir (default: $NEMEQ_CONFIG_DIR)")
    init.set_defaults(local_init=True)

    health = sub.add_parser("health", help="check apiserver health")
    health.set_defaults(remote_api=True, action="health")

    get = sub.add_parser("get", help="get objects via HTTP API")
    get.add_argument("kind")
    get.add_argument("name", nargs="?")
    get.set_defaults(remote_api=True, action="get")

    describe = sub.add_parser("describe", help="describe an object")
    describe.add_argument("kind")
    describe.add_argument("name")
    describe.set_defaults(remote_api=True, action="describe")

    apply_ = sub.add_parser("apply", help="apply JSON manifest")
    apply_.add_argument("-f", "--file", required=True)
    apply_.add_argument("--digest", default=None,
                        help="package digest; enables awilu package staging")
    apply_.add_argument("--package-dir", default=None,
                        help="package files root (default: manifest directory)")
    apply_.set_defaults(remote_api=True, action="apply")

    inst = sub.add_parser(
        "instance", help="instance lifecycle (create/list/status/destroy/uninstall)"
    )
    inst.add_argument("action", choices=["create", "list", "status", "destroy", "uninstall"])
    inst.add_argument("--home", default=None, help="prefix root (default: NEMEQ_HOME or ~/.nemeq)")
    inst.add_argument("--instance", default=None, help="instance name (default: NEMEQ_INSTANCE)")
    inst.add_argument("--state-root", default=None, help="override var root")
    inst.add_argument("--purge", action="store_true", help="with uninstall: remove whole prefix")
    inst.set_defaults(local_instance=True, action_name="instance")

    ins = sub.add_parser("install", help="install Nemeq into a prefix")
    ins.add_argument("--home", default=None)
    ins.add_argument("--instance", default=None)
    ins.add_argument("--state-root", default=None)
    ins.add_argument("--min-glibc", default=None, help="override required glibc")
    ins.set_defaults(local_install=True, action_name="install")

    dep = sub.add_parser("deps", help="dependency delivery (offline wheelhouse)")
    dep.add_argument("action", choices=["install", "verify", "format-check"])
    dep.add_argument("--wheelhouse", required=True, help="directory with *.whl + manifest.sha256")
    dep.add_argument("--target", required=True, help="lib/pydeps destination")
    dep.add_argument("--force", action="store_true", help="overwrite non-empty target")
    dep.set_defaults(local_deps=True, action_name="deps")

    u = sub.add_parser("install-unit", help="generate systemd unit for an instance")
    u.add_argument("--home", default=None)
    u.add_argument("--instance", default=None)
    u.add_argument("--state-root", default=None)
    u.add_argument("--store", default=None)
    u.add_argument("--system", action="store_true", help="system unit (requires root)")
    u.add_argument("--user", default=None, help="home dir for user unit")
    u.add_argument("--dry-run", action="store_true", help="print unit, do not write")
    u.set_defaults(local_unit=True, action_name="install-unit")

    dr = sub.add_parser("doctor", help="diagnose installation (JSON report)")
    dr.add_argument("--home", default=None)
    dr.add_argument("--instance", default=None)
    dr.add_argument("--state-root", default=None)
    dr.add_argument("--store", default=None)
    dr.add_argument("--max-state-bytes", type=int, default=None)
    dr.add_argument("--hardened", action="store_true",
                    help="require sandbox to be enforced")
    dr.set_defaults(local_doctor=True, action_name="doctor")

    stg = sub.add_parser("staging", help="package staging inventory / GC")
    stg.add_argument("action", choices=["list", "stats", "gc", "remove"])
    stg.add_argument(
        "--root", default=None,
        help="staging root; must match NEMEQ_STAGING_ROOT",
    )
    stg.add_argument("--digest", default=None, help="with remove")
    stg.add_argument("--keep", action="append", default=[], help="digest to keep (gc)")
    stg.add_argument("--dry-run", action="store_true", help="with gc")
    stg.add_argument("--force", action="store_true",
                     help="with remove: explicit operator override (audited)")
    stg.add_argument("--reason", default="",
                     help="with remove --force: audit reason")
    stg.set_defaults(local_staging=True, action_name="staging")

    kisib = sub.add_parser("kisib", help="kisib vault (zikru-su, encrypted at rest)")
    kisib.add_argument("epishu")
    kisib.add_argument("action", choices=("init", "put", "get", "list", "delete", "shred"))
    kisib.add_argument("--key")
    kisib.add_argument("--data", help="plaintext for put (UTF-8)")
    kisib.add_argument("--aad", default="")
    kisib.add_argument("--epishu-root")
    kisib.add_argument("--keys-root")
    kisib.set_defaults(local_kisib=True)

    cap = sub.add_parser("kisib-cap", help="kisib capability grants")
    cap.add_argument("action", choices=("issue", "revoke", "list"))
    cap.add_argument("--epishu")
    cap.add_argument("--ops", default="read")
    cap.add_argument("--ttl", type=int, default=3600)
    cap.add_argument("--cap-id")
    cap.add_argument("--caps-path")
    cap.add_argument("--actor", default="")
    cap.set_defaults(local_kisib_cap=True)

    watch = sub.add_parser("watch", help="watch objects")
    watch.add_argument("kind")
    watch.add_argument("--from-rev", type=int, default=0)
    watch.add_argument("--limit", type=int, default=100)
    watch.set_defaults(remote_api=True, action="watch")

    # G17-R5 / #348: реестр внешних инкарнаций (harness_bindings).
    awilu = sub.add_parser("awilu", help="external harness incarnations (G17-R5)")
    awilu.add_argument(
        "awilu_action",
        choices=(
            "digest", "attach", "reconnect", "heartbeat", "detach",
            "revoke", "expire", "list", "incarnations",
        ),
    )
    awilu.add_argument("--state-root", default=None, help="var-root (default: from layout resolver)")
    awilu.add_argument("--epishu-id", default=None)
    awilu.add_argument("--awilu-slug", default=None)
    awilu.add_argument("--harness", default=None)
    awilu.add_argument("--host", default=None)
    awilu.add_argument("--workspace", default=None)
    awilu.add_argument("--session-id", default=None)
    awilu.add_argument("--incarnation-id", default=None)
    awilu.add_argument("--epoch", type=int, default=None)
    awilu.add_argument("--status", default=None)
    awilu.add_argument("path", nargs="?", default=None,
                       help="package directory for digest")
    awilu.set_defaults(local_awilu=True)
    return parser


def _kisib_cap_path(args: argparse.Namespace) -> Path:
    if args.caps_path:
        return Path(args.caps_path)
    env = os.environ.get("NEMEQ_KISIB_CAPS_PATH")
    if env:
        return Path(env)
    return Path.home() / ".nemeq" / "kisib" / "caps.jsonl"


def _kisib_cap(args: argparse.Namespace) -> int:
    """Гранты kisib. Exit 40 — ошибка входа/операции."""
    from massaru.kisib_caps import CapError, CapabilityStore

    store = CapabilityStore(_kisib_cap_path(args))
    try:
        if args.action == "issue":
            if not args.epishu:
                print(json.dumps({"title": "Invalid", "detail": "--epishu is required"}))
                return 40
            ops = [op.strip() for op in args.ops.split(",") if op.strip()]
            out = store.issue(args.epishu, ops, ttl=args.ttl, actor=args.actor)
            print(json.dumps(out, ensure_ascii=False))
        elif args.action == "revoke":
            if args.cap_id:
                ok = store.revoke(args.cap_id)
                print(json.dumps({"revoked": ok, "cap_id": args.cap_id}))
            elif args.epishu:
                count = store.revoke_epishu(args.epishu)
                print(json.dumps({"revoked": count, "epishu": args.epishu}))
            else:
                print(json.dumps({"title": "Invalid", "detail": "--cap-id or --epishu required"}))
                return 40
        elif args.action == "list":
            items = [
                {"cap_id": rec["cap_id"], "epishu": rec.get("epishu"),
                 "ops": rec.get("ops"), "expires_at": rec.get("expires_at"),
                 "revoked": bool(rec.get("revoked"))}
                for rec in store._caps.values()  # noqa: SLF001 - CLI-инспекция
            ]
            print(json.dumps(sorted(items, key=lambda x: str(x["cap_id"])), ensure_ascii=False))
        return 0
    except CapError as exc:
        print(json.dumps({"title": "CapError", "detail": str(exc)}))
        return 40


def _kisib_roots(args: argparse.Namespace) -> tuple[Path, Path]:
    from massaru.layout import resolve_all

    epishu_root = Path(args.epishu_root) if args.epishu_root else Path(resolve_all().store).parent / "epishu"
    keys_root = Path(args.keys_root) if args.keys_root else Path.home() / ".nemeq" / "keys"
    return epishu_root, keys_root


def _kisib(args: argparse.Namespace) -> int:
    """kisib CLI: exit codes 40–49 (VAULT_v0.1 §7)."""
    from massaru.kisib import KisibError, KisibLocked, KisibTampered, KisibVault

    epishu_root, keys_root = _kisib_roots(args)
    vault = KisibVault(args.epishu, epishu_root, keys_root)
    try:
        if args.action == "init":
            vault.init()
            print(json.dumps({"ok": True, "epishu": args.epishu, "vault": str(vault.root)}))
        elif args.action == "put":
            if not args.key:
                print(json.dumps({"title": "Invalid", "detail": "--key is required"}))
                return 40
            data = args.data if args.data is not None else sys.stdin.buffer.read()
            out = vault.put(args.key, data.encode("utf-8") if isinstance(data, str) else data,
                            aad=args.aad.encode())
            print(json.dumps(out, ensure_ascii=False))
        elif args.action == "get":
            if not args.key:
                print(json.dumps({"title": "Invalid", "detail": "--key is required"}))
                return 40
            sys.stdout.buffer.write(vault.get(args.key))
            sys.stdout.buffer.write(b"\n")
        elif args.action == "list":
            print(json.dumps(vault.list(), ensure_ascii=False))
        elif args.action == "delete":
            if not args.key:
                print(json.dumps({"title": "Invalid", "detail": "--key is required"}))
                return 40
            print(json.dumps({"deleted": vault.delete(args.key), "key": args.key}))
        elif args.action == "shred":
            vault.shred()
            print(json.dumps({"ok": True, "epishu": args.epishu, "shredded": True}))
        return 0
    except KisibLocked as exc:
        print(json.dumps({"title": "Locked", "detail": str(exc)}))
        return 41
    except KisibTampered as exc:
        print(json.dumps({"title": "Tampered", "detail": str(exc)}))
        return 42
    except KisibError as exc:
        print(json.dumps({"title": "KisibError", "detail": str(exc)}))
        return 40


def _remote(args: argparse.Namespace) -> int:
    """Выполнить команду через HTTP API (get/describe/apply/watch/health)."""
    config = load_config()
    client = Client(resolve_url(args.api_url, config), resolve_actor(args.actor, config))
    action = args.action
    if action == "health":
        code, out = commands.cmd_health(client)
    elif action == "get":
        code, out = commands.cmd_get(client, args.kind, args.name)
    elif action == "describe":
        code, out = commands.cmd_describe(client, args.kind, args.name)
    elif action == "apply":
        try:
            manifest = Path(args.file).read_text(encoding="utf-8")
        except OSError as exc:
            print(json.dumps({"title": "Invalid", "detail": str(exc)}))
            return 1
        digest = getattr(args, "digest", None)
        package_dir = getattr(args, "package_dir", None)
        if digest is not None:
            code, out = commands.cmd_apply(
                client,
                manifest,
                manifest_path=Path(args.file),
                digest=digest,
                package_dir=package_dir,
            )
        else:
            code, out = commands.cmd_apply(client, manifest)
    elif action == "watch":
        code, out = commands.cmd_watch(client, args.kind, from_rev=args.from_rev, limit=args.limit)
    else:
        print(json.dumps({"title": "Invalid", "detail": "unknown action"}))
        return 2
    if out:
        print(out)
    return 0 if code < 400 else 1


def _all_epishus(client: Client) -> list[dict]:
    """Read every page; only an empty next-token proves completeness."""
    items: list[dict] = []
    token: str | None = None
    seen: set[str] = set()
    while True:
        page = client.list("epishus", limit=1000, continue_token=token)
        items.extend(page.get("items") or [])
        metadata = page.get("metadata")
        if not isinstance(metadata, dict) or "continue" not in metadata:
            raise RuntimeError("Epishu list has no pagination metadata")
        token = metadata.get("continue") or None
        if not token:
            return items
        if token in seen:
            raise RuntimeError("Epishu pagination loop")
        seen.add(token)


def main(argv: list[str] | None = None) -> int:
    """Точка входа: HTTP-команды в _remote, локальные store-команды здесь."""
    args = build_parser().parse_args(argv)
    if getattr(args, "local_awilu", False):
        from .awilu import print_cli_awilu

        return print_cli_awilu(args)
    if getattr(args, "local_kisib", False):
        return _kisib(args)
    if getattr(args, "local_kisib_cap", False):
        return _kisib_cap(args)
    if getattr(args, "local_staging", False):
        try:
            root = staging_mod.resolve_staging_root(args.root)
        except staging_mod.StagingRootMismatch as exc:
            print(json.dumps(
                {"title": exc.code, "detail": exc.message},
                ensure_ascii=False, sort_keys=True,
            ))
            return 409
        if args.action in ("remove", "gc") and not args.force:
            config = load_config()
            client = Client(
                resolve_url(args.api_url, config), resolve_actor(args.actor, config)
            )
            try:
                # Hold the staging lock across API snapshot + deletion; an
                # install committing a new reference must take the same lock.
                with staging_mod.staging_lock(root):
                    items = _all_epishus(client)
                    references = staging_mod.install_references_from_epishus(items)
                    used = staging_mod.used_digests(references)
                    code, payload = staging_mod.run_cli_staging(
                        args.action,
                        root,
                        digest=args.digest,
                        keep=args.keep,
                        used=used,
                        complete=True,
                        references=references,
                        references_complete=True,
                        dry_run=args.dry_run,
                        force=False,
                        actor=args.actor or "",
                        reason=args.reason,
                        lock=False,
                    )
            except (ApiError, staging_mod.StagingError, RuntimeError) as exc:
                print(json.dumps(
                    {"title": "StateUnknown", "detail": str(exc)},
                    ensure_ascii=False, sort_keys=True,
                ))
                return 409
            print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
            return code
        code, payload = staging_mod.run_cli_staging(
            args.action,
            root,
            digest=args.digest,
            keep=args.keep,
            dry_run=args.dry_run,
            force=args.force,
            actor=args.actor or "",
            reason=args.reason,
        )
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return code
    if getattr(args, "local_doctor", False):
        kw = {}
        if args.max_state_bytes is not None:
            kw["max_state_bytes"] = args.max_state_bytes
        code, payload = doctor_mod.run_cli_doctor(
            home=args.home,
            instance=args.instance,
            state_root=args.state_root,
            store=args.store,
            hardened=args.hardened,
            **kw,
        )
        print(json.dumps(payload, ensure_ascii=False))
        return code
    if getattr(args, "local_unit", False):
        code, payload = unit_mod.run_cli_unit(
            home=args.home,
            instance=args.instance,
            state_root=args.state_root,
            store=args.store,
            system=args.system,
            user=args.user,
            write=not args.dry_run,
        )
        print(json.dumps(payload, ensure_ascii=False))
        return code
    if getattr(args, "local_deps", False):
        code, payload = deps_mod.run_cli_deps(
            args.action,
            wheelhouse=args.wheelhouse,
            target=args.target,
            force=args.force,
        )
        print(json.dumps(payload, ensure_ascii=False))
        return code
    if getattr(args, "local_install", False):
        code, payload = install_mod.run_cli_install(
            home=args.home,
            instance=args.instance,
            state_root=args.state_root,
            min_glibc=args.min_glibc,
        )
        print(json.dumps(payload, ensure_ascii=False))
        return code
    if getattr(args, "local_instance", False):
        code, payload = instance_mod.run_cli_action(
            args.action,
            home=args.home,
            instance=args.instance,
            state_root=args.state_root,
            store=None,
            purge=args.purge,
        )
        print(json.dumps(payload, ensure_ascii=False))
        return code
    if getattr(args, "local_init", False):
        from .init import run_init
        config_dir = args.config_dir or os.environ.get("NEMEQ_CONFIG_DIR")
        if not config_dir:
            print(json.dumps({"title": "InvalidConfig",
                              "detail": "--config-dir or NEMEQ_CONFIG_DIR required"},
                             ensure_ascii=False))
            return 1
        config = load_config()
        client = Client(resolve_url(args.api_url, config),
                        resolve_actor(args.actor, config) or "root")
        code, payload = run_init(config_dir, client)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return code
    if getattr(args, "remote_api", False):
        return _remote(args)
    if getattr(args, "command", None) != "store":
        print(json.dumps({"title": "Invalid", "detail": "unknown action"}))
        return 2
    path = Path(args.store)
    if args.action == "snapshot":
        rev = store_fsck.snapshot(path)
        print(json.dumps({"snapshotRev": rev}))
        return 0
    if args.action == "fsck":
        report = store_fsck.fsck(path, repair=args.repair, remote=args.remote)
    else:
        report = store_fsck.verify(path, remote=args.remote)
    print(json.dumps(report.to_dict(), ensure_ascii=False))
    return 0 if report.ok else 1

if __name__ == "__main__":
    sys.exit(main())
