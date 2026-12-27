"""G20 #376: initialize Kalam Installation and Kalam resources from a config dir."""
from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

from .client import ApiError


def _env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                out[key.strip()] = value.strip()
    except OSError:
        pass
    return out


def build_init_manifests(config_dir: str | Path) -> tuple[dict, dict]:
    conf = Path(config_dir)
    kalam = tomllib.loads((conf / "kalam.toml").read_text(encoding="utf-8"))
    kalam_llm = tomllib.loads((conf / "kalam_llm.toml").read_text(encoding="utf-8"))
    # token_ref указывает на NEMEQ_KALAM_TOKEN в secrets/ui.env — проверяем
    # наличие ключа (значение в API не передаём), иначе Kalam будет без токена
    env = _env(conf / "secrets" / "ui.env")
    if not env.get("NEMEQ_KALAM_TOKEN"):
        raise ValueError("NEMEQ_KALAM_TOKEN missing in secrets/ui.env")
    name = str(kalam["name"])
    # Пути ОС не хардкодятся: значения из kalam.toml ([data_dir]/[run_dir])
    # или из окружения (NEMEQ_STATE_ROOT/NEMEQ_RUN_DIR); без них — ошибка.
    state_dir = kalam.get("data_dir") or os.environ.get("NEMEQ_STATE_ROOT")
    run_dir = kalam.get("run_dir") or os.environ.get("NEMEQ_RUN_DIR")
    if not state_dir:
        raise ValueError("state_dir required: [data_dir] in kalam.toml or NEMEQ_STATE_ROOT")
    if not run_dir:
        raise ValueError("run_dir required: [run_dir] in kalam.toml or NEMEQ_RUN_DIR")
    installation = {
        "apiVersion": "nemeq.io/v1alpha1", "kind": "Installation",
        "metadata": {"name": name},
        "spec": {
            "kalam_id": str(kalam["kalam_id"]),
            "installation_id": str(kalam["installation_id"]),
            "profile": str(kalam.get("profile", "minimal")),
            "epoch": 1,
            "state_dir": state_dir,
            "run_dir": run_dir,
        },
    }
    endpoint = str(kalam_llm.get("endpoint", "127.0.0.1:8455"))
    kal = {
        "apiVersion": "nemeq.io/v1alpha1", "kind": "Kalam",
        "metadata": {"name": name},
        "spec": {
            "name": name,
            "llm_endpoint": endpoint,
            "token_ref": "secrets/ui.env:NEMEQ_KALAM_TOKEN",
        },
    }
    return installation, kal


def run_init(config_dir: str | Path, client) -> tuple[int, dict]:
    try:
        installation, kal = build_init_manifests(config_dir)
    except Exception as exc:  # noqa: BLE001
        return 1, {"title": "InvalidConfig", "detail": str(exc)}
    out: dict = {"installation": None, "kalam": None}
    for plural, body, key in (("installations", installation, "installation"),
                              ("kalams", kal, "kalam")):
        try:
            out[key] = client.create(plural, body)
        except ApiError as exc:
            if exc.status == 409:
                existing = client.get(plural, body["metadata"]["name"])
                # 409 не маскирует drift: сверяем spec, расхождение — ошибка
                if isinstance(existing, dict) and existing.get("spec") != body["spec"]:
                    return 1, {"title": "InitConflict",
                               "detail": f"{key} exists with different spec"}
                out[key] = existing
            else:
                return 1, {"title": "InitFailed", "detail": str(exc)}
        except Exception as exc:  # noqa: BLE001
            return 1, {"title": "InitFailed", "detail": str(exc)}
    return 0, out
