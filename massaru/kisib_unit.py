"""Генерация systemd-юнита для kisib-сервиса (VAULT_v0.1 §1).

Ограничения как у основного юнита (`massaru/unit.py`):
- абсолютные пути, без `%h`/`%u` и прочих specifiers;
- ReadWritePaths только epishu/keys/run; ProtectSystem=strict, NoNewPrivileges;
- EnvironmentFile — по желанию, uid-map задаётся явно.
"""

from __future__ import annotations

import sys
from pathlib import Path

FORBIDDEN = ("%h", "%u", "%U", "%s", "%S", "%t")


class KisibUnitError(Exception):
    pass


def render_kisib_unit(
    *,
    service_user: str,
    epishu_root: str | Path,
    keys_root: str | Path,
    sock_path: str | Path = "/run/nemeq/kisib.sock",
    uid_map: str = "0:root,999:nemeq",
    python: str | None = None,
    pythonpath: str | None = None,
) -> str:
    python = python or sys.executable
    epishu_root = Path(epishu_root)
    keys_root = Path(keys_root)
    sock = Path(sock_path)
    # PYTHONPATH не хардкодим: путь развёртывания передаёт вызывающий.
    pythonpath_line = f"Environment=PYTHONPATH={pythonpath}\n" if pythonpath else ""
    unit = f"""[Unit]
Description=kisib — encrypted vault (zikru-su)
After=network.target

[Service]
Type=simple
User={service_user}
Group={service_user}
{pythonpath_line}Environment=NEMEQ_KISIB_SOCK={sock}
Environment=NEMEQ_KISIB_EPISHU_ROOT={epishu_root}
Environment=NEMEQ_KISIB_KEYS_ROOT={keys_root}
Environment=NEMEQ_KISIB_UID_MAP={uid_map}
ExecStart={python} -m massaru.kisib_server
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths={epishu_root} {keys_root} {sock.parent}

[Install]
WantedBy=multi-user.target
"""
    bad = [marker for marker in FORBIDDEN if marker in unit]
    if bad:
        raise KisibUnitError(f"forbidden specifiers in unit: {bad}")
    return unit
