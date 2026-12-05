"""Mudu — интеллектуальный шлюз моделей (Subur).

Границы (ADDENDUM Mudu v0.3):
  * Mudu выбирает модель и строит workflow; ключей провайдеров не видит;
  * единственный egress к провайдерам — Idu (`POST /v1/call`, атомарный шаг);
  * health и карантин — у Idu; Mudu читает каталог и деградирует по политике;
  * trace содержит выбранную и фактическую модель, но не chain-of-thought.

Поток: awilu → Mudu (`POST /v1/turn`) → Idu (`/v1/call` на каждый шаг) → провайдер.
"""

from .config import MuduConfig, ModelSpec, Profile, Step, load_config
from .catalog import Selection, choose
from .client import IduClient, IduError
from .gateway import Mudu

__all__ = [
    "IduClient",
    "IduError",
    "ModelSpec",
    "Mudu",
    "MuduConfig",
    "Profile",
    "Selection",
    "Step",
    "choose",
    "load_config",
]
