"""Запуск Idu (Subur-агент egress): `python -m idu --config <toml>`."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys

from .authz import CapdFileAuthorizer
from .cache import FileCache
from .grant import load_public_key
from .config import GatewayConfig, load_config
from .epoch import EpochGate
from .gateway import Gateway
from .lease import LeaseStore
from .quota import Quota, QuotaStore
from .server import serve, serve_uds
from .transport import UrllibTransport


def build(config: GatewayConfig, capd_path: str | None = None) -> Gateway:
    if capd_path is None and config.capd_state_path is None:
        raise SystemExit("capd state path is required (--capd or gateway.capd_state_path)")
    authorizer = CapdFileAuthorizer(capd_path or config.capd_state_path)
    quota = None
    if config.hisabu_path is not None or config.ledger_path is not None:
        if config.hisabu_path is not None:
            db_path = config.hisabu_path
        else:
            # Легаси ledger.jsonl остаётся источником импорта; новый ledger —
            # соседний SQLite-файл, старый файл не перезаписывается.
            db_path = config.ledger_path.with_suffix(".hisabu.sqlite")
        fresh = not db_path.exists()
        max_call_timeout = max(
            [config.default_timeout_s]
            + [provider.timeout_s for provider in config.providers.values()]
        )
        quota = QuotaStore(
            db_path,
            config.quotas,
            default=config.quota_default,
            installation=config.installation,
            subsystem=config.subsystem,
            default_ttl_s=max(300.0, max_call_timeout),
            max_call_timeout_s=max_call_timeout,
            policy_snapshot=config.hisabu_policy_snapshot,
        )
        if fresh and config.ledger_path is not None and config.ledger_path.exists():
            quota.import_legacy(
                config.ledger_path,
                source_id=str(config.ledger_path),
            )
        quota.sweep()
    dev = os.environ.get("NEMEQ_IDU_DEV") == "1"
    cache_path = os.environ.get("NEMEQ_IDU_CACHE_PATH")
    pubkey_path = os.environ.get("NEMEQ_IDU_PUBKEY")
    require_grant = os.environ.get("NEMEQ_IDU_REQUIRE_GRANT") == "1"
    service_id = os.environ.get("NEMEQ_IDU_SERVICE_ID", "")
    fencing_raw = os.environ.get("NEMEQ_IDU_FENCING_TOKEN", "")
    if not dev:
        missing = [
            name for name, value in (
                ("NEMEQ_IDU_REQUIRE_GRANT=1", "1" if require_grant else ""),
                ("NEMEQ_IDU_PUBKEY", pubkey_path or ""),
                ("NEMEQ_IDU_CACHE_PATH", cache_path or ""),
                ("NEMEQ_IDU_SERVICE_ID", service_id),
                ("NEMEQ_IDU_FENCING_TOKEN", fencing_raw),
            ) if not value
        ]
        if missing:
            raise SystemExit("production requires: " + ", ".join(missing))
    if require_grant and not pubkey_path:
        raise SystemExit("NEMEQ_IDU_REQUIRE_GRANT=1 requires NEMEQ_IDU_PUBKEY")
    cache = FileCache(cache_path) if cache_path else None
    public_key = load_public_key(pubkey_path) if pubkey_path else None
    return Gateway(
        config,
        authorizer=authorizer,
        transport=UrllibTransport(),
        quota=quota,
        cache=cache,
        grant_public_key=public_key,
        require_grant=require_grant,
        service_id=os.environ.get("NEMEQ_IDU_SERVICE_ID", ""),
        fencing_token=int(os.environ.get("NEMEQ_IDU_FENCING_TOKEN", "0")),
        lease=LeaseStore(default_ttl_s=config.lease_ttl_s),
        epoch_gate=EpochGate(),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="idu")
    parser.add_argument("--config", required=True)
    parser.add_argument("--capd", default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8711)
    parser.add_argument(
        "--uds",
        default=None,
        help="Unix domain socket path (proto profile, APP §4.2a); overrides --host/--port",
    )
    parser.add_argument(
        "--uds-gid",
        type=int,
        default=None,
        help="group id owning the UDS (default: NEMEQ_IDU_UDS_GID)",
    )
    parser.add_argument(
        "--uds-mode",
        default="0660",
        help="UDS permissions in octal (default 0660)",
    )
    parser.add_argument("--check", action="store_true", help="проверить конфиг и выйти")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.check:
        build(config, args.capd)
        print(
            json.dumps(
                {
                    "providers": sorted(config.providers),
                    "default_timeout_s": config.default_timeout_s,
                    "audit": str(config.audit_path) if config.audit_path else None,
                    "ledger": str(config.ledger_path) if config.ledger_path else None,
                    "hisabu": str(config.hisabu_path) if config.hisabu_path else (
                        str(config.ledger_path.with_suffix(".hisabu.sqlite"))
                        if config.ledger_path else None
                    ),
                    "quotas": sorted(config.quotas),
                },
                ensure_ascii=False,
            )
        )
        return 0

    gateway = build(config, args.capd)
    if args.uds:
        gid = args.uds_gid
        if gid is None:
            env_gid = os.environ.get("NEMEQ_IDU_UDS_GID", "")
            gid = int(env_gid) if env_gid.strip() else None
        mode = int(args.uds_mode, 8)
        print(f"llm-gateway on unix://{args.uds} mode={mode:04o} gid={gid}", file=sys.stderr)
        # SIGTERM → graceful exit: сокет снимается в finally serve_uds (T8.1).
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        serve_uds(gateway, args.uds, gid=gid, mode=mode)
        return 0
    print(f"llm-gateway on http://{args.host}:{args.port}", file=sys.stderr)
    serve(gateway, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
