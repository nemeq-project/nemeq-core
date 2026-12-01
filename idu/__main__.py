"""Запуск Idu (Subur-агент egress): `python -m idu --config <toml>`."""

from __future__ import annotations

import argparse
import json
import sys

from .authz import CapdFileAuthorizer
from .config import GatewayConfig, load_config
from .gateway import Gateway
from .quota import Quota, QuotaStore
from .server import serve
from .transport import UrllibTransport


def build(config: GatewayConfig, capd_path: str | None = None) -> Gateway:
    if capd_path is None and config.capd_state_path is None:
        raise SystemExit("capd state path is required (--capd or gateway.capd_state_path)")
    authorizer = CapdFileAuthorizer(capd_path or config.capd_state_path)
    quota = QuotaStore(config.ledger_path) if config.ledger_path else None
    return Gateway(config, authorizer=authorizer, transport=UrllibTransport(), quota=quota)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="idu")
    parser.add_argument("--config", required=True)
    parser.add_argument("--capd", default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8711)
    parser.add_argument("--check", action="store_true", help="проверить конфиг и выйти")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.check:
        print(
            json.dumps(
                {
                    "providers": sorted(config.providers),
                    "default_timeout_s": config.default_timeout_s,
                    "audit": str(config.audit_path) if config.audit_path else None,
                    "ledger": str(config.ledger_path) if config.ledger_path else None,
                },
                ensure_ascii=False,
            )
        )
        return 0

    gateway = build(config, args.capd)
    print(f"llm-gateway on http://{args.host}:{args.port}", file=sys.stderr)
    serve(gateway, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
