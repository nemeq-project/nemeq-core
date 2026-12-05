"""Запуск Mudu: `python -m mudu --config <toml>`."""

from __future__ import annotations

import argparse
import json

from .client import IduClient
from .config import load_config
from .gateway import Mudu
from .server import serve


def build(path: str) -> tuple[object, Mudu]:
    config = load_config(path)
    client = IduClient(
        base_url=config.idu.base_url,
        uds=config.idu.uds,
        agent=config.idu.agent,
        timeout_s=config.idu.timeout_s,
    )
    return config, Mudu(config, client)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mudu")
    parser.add_argument("--config", required=True)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)

    config, mudu = build(args.config)
    if args.check:
        print(
            json.dumps(
                {
                    "models": [m.key for m in config.models],
                    "profiles": {p.name: p.version for p in config.profiles.values()},
                    "idu": config.idu.base_url or config.idu.uds,
                },
                ensure_ascii=False,
            )
        )
        return 0

    serve(
        mudu,
        host=args.host or config.host,
        port=args.port if args.port is not None else config.port,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
