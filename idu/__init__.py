"""llm-gateway — единственный egress к провайдерам моделей.

Границы (ARCHITECTURE v0.3):
  * worker не видит ключи и endpoint'ы провайдеров;
  * gateway проверяет право `llm.call` (capd), считает квоту, пишет аудит;
  * не принимает решений о сессии, не держит контекст;
  * таймаут LLM = unknown: исход вызова неизвестен, безусловного повтора нет.
"""

from .errors import (
    GatewayError,
    LLMError,
    QatumDenied,
    QuotaExceeded,
    TimeoutUnknown,
)
from .gateway import CallRequest, CallResult, Gateway
from .providers import OpenAICompatibleProvider, ProviderConfig

__all__ = [
    "CallRequest",
    "CallResult",
    "Gateway",
    "GatewayError",
    "LLMError",
    "OpenAICompatibleProvider",
    "ProviderConfig",
    "QatumDenied",
    "QuotaExceeded",
    "TimeoutUnknown",
]
