"""Конфигурация Mudu: каталог моделей и профили workflow.

Формат TOML:

    [gateway]
    port = 8713
    default_profile = "default"

    [gateway.idu]
    base_url = "http://127.0.0.1:8712"   # или uds = "/run/nemeq-proto/idu.sock"
    agent = "mudu"
    timeout_s = 120

    [[models]]
    provider = "deepseek"
    model = "deepseek-chat"
    context_window = 64000
    price_in_per_mtok = 0.2
    price_out_per_mtok = 0.8
    tags = ["fast", "cheap"]
    enabled = true

    [profiles.default]
    version = 1

    [[profiles.default.steps]]
    id = "generate"
    tags = ["cheap"]
    min_context = 32000
    on_timeout = "unknown"
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str
    context_window: int = 0
    price_in_per_mtok: float | None = None
    price_out_per_mtok: float | None = None
    tags: tuple[str, ...] = ()
    enabled: bool = True

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model}"

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "model": self.model,
            "context_window": self.context_window,
            "price_in_per_mtok": self.price_in_per_mtok,
            "price_out_per_mtok": self.price_out_per_mtok,
            "tags": list(self.tags),
            "enabled": self.enabled,
        }


@dataclass(frozen=True)
class Step:
    id: str
    kind: str = "generate"
    tags: tuple[str, ...] = ()
    min_context: int = 0
    on_timeout: str = "unknown"
    on_fail: str = "reject"


@dataclass(frozen=True)
class Profile:
    name: str
    version: int
    steps: tuple[Step, ...]

    def to_dict(self) -> dict:
        return {"name": self.name, "version": self.version}


@dataclass(frozen=True)
class IduEndpoint:
    base_url: str | None = None
    uds: str | None = None
    agent: str = "mudu"
    timeout_s: float = 120.0


@dataclass(frozen=True)
class MuduConfig:
    models: tuple[ModelSpec, ...]
    profiles: dict[str, Profile]
    idu: IduEndpoint
    default_profile: str = "default"
    max_tokens_per_call: int = 131072
    port: int = 8713
    host: str = "127.0.0.1"
    audit_path: Path | None = None

    def profile(self, name: str | None) -> Profile:
        key = name or self.default_profile
        try:
            return self.profiles[key]
        except KeyError as exc:
            raise ConfigError(f"unknown profile: {key}") from exc

    def models_enabled(self) -> tuple[ModelSpec, ...]:
        return tuple(m for m in self.models if m.enabled)


def _step(raw: dict) -> Step:
    step_id = str(raw.get("id") or "")
    if not step_id:
        raise ConfigError("step.id is required")
    return Step(
        id=step_id,
        kind=str(raw.get("kind", "generate")),
        tags=tuple(str(t) for t in raw.get("tags", ())),
        min_context=int(raw.get("min_context", 0)),
        on_timeout=str(raw.get("on_timeout", "unknown")),
        on_fail=str(raw.get("on_fail", "reject")),
    )


def load_config(path: str | Path) -> MuduConfig:
    raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))

    models_raw = raw.get("models") or []
    if not models_raw:
        raise ConfigError("no [[models]] in config")
    models = []
    for spec in models_raw:
        if "provider" not in spec or "model" not in spec:
            raise ConfigError("models[]: provider and model are required")
        models.append(
            ModelSpec(
                provider=str(spec["provider"]),
                model=str(spec["model"]),
                context_window=int(spec.get("context_window", 0)),
                price_in_per_mtok=spec.get("price_in_per_mtok"),
                price_out_per_mtok=spec.get("price_out_per_mtok"),
                tags=tuple(str(t) for t in spec.get("tags", ())),
                enabled=bool(spec.get("enabled", True)),
            )
        )

    profiles: dict[str, Profile] = {}
    for name, spec in (raw.get("profiles") or {}).items():
        steps = tuple(_step(s) for s in spec.get("steps", ()))
        if not steps:
            raise ConfigError(f"profile {name}: at least one step is required")
        profiles[name] = Profile(
            name=name,
            version=int(spec.get("version", 1)),
            steps=steps,
        )
    if not profiles:
        raise ConfigError("no [profiles.*] in config")

    gate = raw.get("gateway", {})
    idu_raw = gate.get("idu", {})
    if not idu_raw.get("base_url") and not idu_raw.get("uds"):
        raise ConfigError("gateway.idu: base_url or uds is required")
    idu = IduEndpoint(
        base_url=idu_raw.get("base_url"),
        uds=idu_raw.get("uds"),
        agent=str(idu_raw.get("agent", "mudu")),
        timeout_s=float(idu_raw.get("timeout_s", 120.0)),
    )

    default_profile = str(gate.get("default_profile", "default"))
    if default_profile not in profiles:
        raise ConfigError(f"default_profile {default_profile!r} not found")

    return MuduConfig(
        models=tuple(models),
        profiles=profiles,
        idu=idu,
        default_profile=default_profile,
        max_tokens_per_call=int(gate.get("max_tokens_per_call", 131072)),
        port=int(gate.get("port", 8713)),
        host=str(gate.get("host", "127.0.0.1")),
        audit_path=Path(gate["audit_path"]) if gate.get("audit_path") else None,
    )
