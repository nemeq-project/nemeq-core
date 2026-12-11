"""Конфигурация llm-gateway.

Ключи провайдеров живут только здесь и не покидают процесс gateway
(инвариант 02a: процесс awilu их не видит). `Secret` маскируется в repr,
поэтому случайный лог не раскрывает токен.
"""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Secret:
    """Значение секрета. `repr`/`str` не раскрывают содержимое."""

    value: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.value:
            raise ConfigError("empty secret")

    def __repr__(self) -> str:  # pragma: no cover - тривиально
        return "Secret(***)"

    __str__ = __repr__

    def reveal(self) -> str:
        return self.value


def load_secret(env_name: str | None, file_path: str | Path | None) -> Secret:
    """Env приоритетнее файла. Файл обязан быть 0600 и не симлинком."""
    if env_name:
        raw = os.environ.get(env_name)
        if raw:
            return Secret(raw.strip())
    if file_path:
        path = Path(file_path)
        if path.is_symlink():
            raise ConfigError(f"secret file is a symlink: {path}")
        try:
            mode = path.stat().st_mode
        except OSError as exc:
            raise ConfigError(f"secret file unreadable: {path}: {exc}") from exc
        if stat.S_IMODE(mode) & 0o077:
            raise ConfigError(f"secret file must be 0600: {path}")
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            raise ConfigError(f"secret file is empty: {path}")
        return Secret(text)
    raise ConfigError("no secret source: set env or file")


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    api_key: Secret
    default_model: str | None = None
    timeout_s: float = 300.0
    # Цена в рублях за 1M токенов; None — стоимость не считается.
    price_input_per_mtok: float | None = None
    price_output_per_mtok: float | None = None
    # Метаданные каталога для Mudu (health-пробы отдельны).
    context_window: int = 0
    tags: tuple[str, ...] = ()

    def __repr__(self) -> str:  # pragma: no cover - тривиально
        return f"ProviderConfig(name={self.name!r}, base_url={self.base_url!r})"


@dataclass(frozen=True)
class GatewayConfig:
    providers: dict[str, ProviderConfig]
    default_timeout_s: float = 300.0
    max_tokens_per_call: int = 131_072
    lease_ttl_s: float = 30.0
    audit_path: Path | None = None
    ledger_path: Path | None = None
    capd_state_path: Path | None = None

    def provider(self, name: str) -> ProviderConfig:
        try:
            return self.providers[name]
        except KeyError as exc:
            raise ConfigError(f"unknown provider: {name}") from exc


def load_config(path: str | Path, *, environ: dict[str, str] | None = None) -> GatewayConfig:
    """Читает TOML. Формат:

        [gateway]
        default_timeout_s = 300
        max_tokens_per_call = 131072

        [providers.routerai]
        base_url = "https://routerai.ru/api/v1"
        api_key_env = "ROUTERAI_API_KEY"
        api_key_file = "/run/secrets/routerai"
        default_model = "deepseek/deepseek-v4.1-flash"
        price_input_per_mtok = 30.0
        price_output_per_mtok = 120.0
    """
    raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    gate = raw.get("gateway", {})
    providers_raw = raw.get("providers", {})
    if not providers_raw:
        raise ConfigError("no [providers.*] in config")

    providers: dict[str, ProviderConfig] = {}
    for name, spec in providers_raw.items():
        if "base_url" not in spec:
            raise ConfigError(f"provider {name}: base_url is required")
        key = load_secret(
            spec.get("api_key_env"),
            spec.get("api_key_file"),
        )
        providers[name] = ProviderConfig(
            name=name,
            base_url=str(spec["base_url"]).rstrip("/"),
            api_key=key,
            default_model=spec.get("default_model"),
            timeout_s=float(spec.get("timeout_s", gate.get("default_timeout_s", 300.0))),
            price_input_per_mtok=spec.get("price_input_per_mtok"),
            price_output_per_mtok=spec.get("price_output_per_mtok"),
            context_window=int(spec.get("context_window", 0)),
            tags=tuple(str(t) for t in spec.get("tags", ())),
        )

    return GatewayConfig(
        providers=providers,
        default_timeout_s=float(gate.get("default_timeout_s", 300.0)),
        max_tokens_per_call=int(gate.get("max_tokens_per_call", 131_072)),
        lease_ttl_s=float(gate.get("lease_ttl_s", 30.0)),
        audit_path=Path(gate["audit_path"]) if gate.get("audit_path") else None,
        ledger_path=Path(gate["ledger_path"]) if gate.get("ledger_path") else None,
        capd_state_path=Path(gate["capd_state_path"]) if gate.get("capd_state_path") else None,
    )
