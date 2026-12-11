#!/usr/bin/env python3
"""Smoke issue #105: install zi/su → install-unit → run → stop → wait_down.

Запускать на стенде с systemd (user- или system-scope по флагу). Создаёт
временные образы zi/su с корректным digest в --work, ставит инстанс в --home
под уникальным test-prefix, пишет JSON-лог шагов.

Пример:
    python3 tools/smoke_105_install_lifecycle.py \
        --home <tmp>/nemeq-smoke-105 --work <tmp>/nemeq-smoke-105-work --system
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from massaru.images import image_digest  # noqa: E402


def _make_image(root: Path, kind: str) -> Path:
    image = root / kind
    image.mkdir(parents=True, exist_ok=True)
    (image / "body.toml").write_text(f'kind = "{kind}"\n', encoding="utf-8")
    (image / "manifest.json").write_text(json.dumps({
        "kind": kind, "name": kind, "version": "0",
        "digest": image_digest(image),
    }), encoding="utf-8")
    return image


def _run(cmd: list[str], env: dict[str, str]) -> dict:
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
    out = proc.stdout.strip().splitlines()
    payload = {}
    if out:
        try:
            payload = json.loads(out[-1])
        except json.JSONDecodeError:
            payload = {"raw": out[-1]}
    return {"cmd": cmd, "rc": proc.returncode,
            "stdout": payload, "stderr": proc.stderr.strip()[-2000:]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--prefix", default=f"smoke-105-{int(time.time())}")
    ap.add_argument("--system", action="store_true")
    args = ap.parse_args(argv)
    work = Path(args.work)
    home = Path(args.home)
    zi, su = _make_image(work, "zi"), _make_image(work, "su")
    env = dict(os.environ, NEMEQ_HOME=str(home), NEMEQ_INSTANCE=args.prefix)
    steps: list[dict] = []
    steps.append(_run([sys.executable, "-m", "massaru", "install",
                       str(zi), str(su)], env))
    unit_args = ["--system"] if args.system else []
    steps.append(_run([sys.executable, "-m", "massaru", "install-unit", *unit_args], env))
    steps.append(_run([sys.executable, "-m", "massaru", "run",
                       args.prefix, *unit_args], env))
    steps.append(_run([sys.executable, "-m", "massaru", "stop",
                       args.prefix, *unit_args], env))
    steps.append(_run([sys.executable, "-m", "massaru", "wait_down",
                       "--timeout", "30", *unit_args], env))
    # повторный старт и kill -9: wait_down обязан дождаться пустого cgroup
    steps.append(_run([sys.executable, "-m", "massaru", "run",
                       args.prefix, *unit_args], env))
    unit = f"nemeq-{args.prefix}.service"
    show = _run(["systemctl", *(["--system"] if args.system else ["--user"]),
                 "show", "-p", "MainPID", "--value", unit], env)
    steps.append(show)
    pid = str(show.get("stdout") or "").strip()
    kill = {"cmd": ["kill", "-9", pid], "rc": 1, "stdout": "", "stderr": "no MainPID"}
    if pid.isdigit() and int(pid) > 0:
        try:
            os.kill(int(pid), 9)
            kill = {"cmd": ["kill", "-9", pid], "rc": 0, "stdout": "", "stderr": ""}
        except OSError as exc:
            kill = {"cmd": ["kill", "-9", pid], "rc": 1, "stdout": "", "stderr": str(exc)}
    steps.append(kill)
    steps.append(_run([sys.executable, "-m", "massaru", "wait_down",
                       "--timeout", "30", *unit_args], env))
    log = {"prefix": args.prefix, "home": str(home), "system": args.system,
           "steps": steps,
           "ok": all(s["rc"] == 0 for s in steps)}
    log_path = work / f"smoke-{args.prefix}.json"
    log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    print(json.dumps(log, ensure_ascii=False))
    return 0 if log["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
