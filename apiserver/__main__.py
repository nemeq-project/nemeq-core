from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from massaru.store import Store

from apiserver.bff_auth import TokenStore
from apiserver.handlers import Api
from apiserver.health import store_status
from apiserver.kalam import SessionLimitStore
from apiserver.openapi import build_openapi
from apiserver.server import serve

PUBLIC: str = "nq"

# G20/#376: явный state-root из CLI (юнит передаёт --state-root <mutable-корень>).
# Env NEMEQ_VAR_ROOT вне home по-прежнему требует явного решения оператора.
_STATE_ROOT: str | None = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nemeq-apiserver")
    parser.add_argument("store", nargs="?", default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--state-root", default=None,
                        help="явный mutable-корень (путь; см. NEMEQ_VAR_ROOT / massaru.layout)")
    return parser


def resolve_store(args: argparse.Namespace) -> Path:
    if args.store:
        return Path(args.store)
    env = os.environ.get("NEMEQ_STORE")
    if env:
        return Path(env)
    from massaru.layout import resolve_all
    return resolve_all(state_root=_STATE_ROOT).store


def identity_snapshot() -> tuple[dict, dict]:
    """Снимок идентичности и состояния стора для `/healthz` (§9.3).

    `rev`/`last_hash` читаются без полного скана: на старте — из `meta.json`
    (его пишет уже открытый Store), а последующие `/healthz` получают живой
    снимок из памяти Store. `instance_id` сверяется с метаданными стора
    (§6.1: авторитет — стор); расхождение выставляет `identityMismatch`, и
    `/healthz` отдаёт код 5 — «сервер лежит» и «identity разъехалась» обязаны
    различаться.

    Отсутствие `instance.toml` — штатный режим «инстанса нет»: возвращается
    пустая identity, и health отвечает `status: no-instance`, а не `ok`.

    Возвращаемый ``status`` — **стартовый fallback** (meta.json/no-Store путь)
    для `/healthz`, если живой ``store_status_fn`` ещё не передан. Штатный
    `/healthz` после старта использует ``Store.health_status()`` и не читает
    meta.json.
    """
    identity: dict = {}
    status: dict = {"rev": 0, "last_hash": "", "fsck": "clean",
                    "store_state": "clean", "read_only": False, "sandbox": {}}
    try:
        from massaru.instance import check_store_identity, load
        from massaru.layout import resolve_all

        resolved = resolve_all(state_root=_STATE_ROOT)
        info = load(resolved)
        identity = {
            "instance": info.name,
            "home_id": info.home_id,
            "store_id": info.store_id,
            "instance_id": info.instance_id,
        }

        status.update(store_status(check_identity=False, state_root=_STATE_ROOT))

        check = check_store_identity(resolved, info)
        if check["mismatch"]:
            status["identityMismatch"] = True
            status["detail"] = check["detail"]
    except Exception as exc:  # noqa: BLE001 - сервер поднимается и без инстанса
        # Диагностика не должна маскировать причину: пишем в stderr, а не молча.
        print(f"health: identity unavailable: {exc}", file=sys.stderr, flush=True)
    return identity, status


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print("nemeq-apiserver 0.1.0")
        return 0
    global _STATE_ROOT
    _STATE_ROOT = args.state_root
    store_path = resolve_store(args)
    store = Store(store_path)
    from massaru.staging import resolve_staging_root
    from .bootstrap import ensure_bootstrap_grants

    # G20 #376: fresh installation needs initial admin/service grants.
    # Fail-closed: без грантов API не стартует (иначе massaru/nqctl получат Forbidden).
    try:
        ensure_bootstrap_grants(store)
    except Exception as exc:  # noqa: BLE001 - bootstrap must be visible
        print(f"apiserver: bootstrap grants failed: {exc}", file=sys.stderr, flush=True)
        store.close()
        return 1

    # T4.2: lease API требует ключ; без него — fail-fast (не генерировать на лету).
    if not os.environ.get("NEMEQ_LEASE_KEY"):
        print("apiserver: NEMEQ_LEASE_KEY is not set (lease API requires key)",
              file=sys.stderr, flush=True)
        store.close()
        return 2
    lease_root = os.environ.get("NEMEQ_LEASE_ROOT") or str(store_path.parent)
    staging_root = resolve_staging_root()
    # W2-1: per-Kalam лимит сессий на пару (kalam, epishu) — из конфига.
    try:
        session_limit = int(os.environ.get("NEMEQ_SESSION_LIMIT", "100"))
    except ValueError:
        raise SystemExit("NEMEQ_SESSION_LIMIT must be an integer")
    api = Api(
        store,
        lambda: store.list("grants/")[0],
        staging_root=staging_root,
        lease_root=lease_root,
        session_limits=SessionLimitStore(limit=session_limit),
        hisabu_db=os.environ.get("NEMEQ_HISABU_DB"),
    )
    identity, status = identity_snapshot()
    bff_auth = None
    bff_kalam_id = os.environ.get("NEMEQ_BFF_KALAM_ID", "")
    token_path = os.environ.get("NEMEQ_BFF_TOKENS", "")
    if token_path:
        if not bff_kalam_id:
            raise SystemExit("NEMEQ_BFF_KALAM_ID is required with NEMEQ_BFF_TOKENS")
        bff_auth = TokenStore.from_file(token_path)

    identity_cache: dict = {}

    def live_store_status() -> dict:
        """Живой scan-free health из уже открытого Store (без verify/scan).

        `identity.json` кэшируется; `instance.toml` перечитывается каждый раз.
        """
        return store_status(store=store, state_root=_STATE_ROOT,
                            identity_cache=identity_cache)

    try:
        serve(api, host=args.host, port=args.port, openapi=build_openapi(),
              identity=identity, store_status=status,
              store_status_fn=live_store_status,
              bff_auth=bff_auth, bff_kalam_id=bff_kalam_id)
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
