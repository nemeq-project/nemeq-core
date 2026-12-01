"""Провайдеры моделей.

Единственный поддерживаемый протокол — OpenAI-совместимый
`POST {base_url}/chat/completions`: его отдают LiteLLM, RouterAI, Polza,
DeepSeek и локальные шлюзы. Несовместимый провайдер получает отдельный
адаптер, но не тянет за собой зависимость в ядро gateway.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import ProviderConfig
from .errors import LLMError
from .quota import Usage
from .transport import Transport


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


@dataclass(frozen=True)
class ProviderReply:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: Usage = field(default_factory=Usage)
    raw_model: str | None = None

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "tool_calls": [call.to_dict() for call in self.tool_calls],
            "finish_reason": self.finish_reason,
            "usage": self.usage.to_dict(),
            "model": self.raw_model,
        }


class OpenAICompatibleProvider:
    def __init__(self, config: ProviderConfig, transport: Transport) -> None:
        self.config = config
        self.transport = transport

    def complete(
        self,
        *,
        model: str,
        messages: list[dict],
        tools: list[dict] | None,
        max_tokens: int | None,
        timeout_s: float,
    ) -> ProviderReply:
        payload: dict = {"model": model, "messages": messages, "stream": False}
        if tools:
            payload["tools"] = tools
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        status, body = self.transport.post_json(
            f"{self.config.base_url}/chat/completions",
            {"Authorization": f"Bearer {self.config.api_key.reveal()}"},
            payload,
            timeout_s,
        )
        if status >= 400:
            detail = body.get("error") if isinstance(body, dict) else None
            if isinstance(detail, dict):
                message = str(detail.get("message") or detail)
            else:
                message = str(detail or body)[:300]
            raise LLMError(status, message)

        try:
            choice = body["choices"][0]
            message = choice.get("message", {})
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(502, "malformed provider response") from exc

        usage_raw = body.get("usage") or {}
        details = usage_raw.get("prompt_tokens_details") or {}
        usage = Usage(
            prompt_tokens=int(usage_raw.get("prompt_tokens", 0) or 0),
            completion_tokens=int(usage_raw.get("completion_tokens", 0) or 0),
            reasoning_tokens=int(
                (usage_raw.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
                or 0
            ),
            cached_tokens=int(details.get("cached_tokens", 0) or 0),
        )

        calls = []
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            calls.append(
                ToolCall(
                    id=str(call.get("id", "")),
                    name=str(fn.get("name", "")),
                    arguments=str(fn.get("arguments", "{}")),
                )
            )

        return ProviderReply(
            text=message.get("content") or "",
            tool_calls=calls,
            finish_reason=str(choice.get("finish_reason") or "stop"),
            usage=usage,
            raw_model=body.get("model"),
        )


def estimate_tokens(messages: list[dict], tools: list[dict] | None = None) -> int:
    """Грубая оценка для предварительной квоты: ~4 символа на токен."""
    chars = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif content is not None:
            chars += len(str(content))
    if tools:
        chars += len(str(tools))
    return max(1, chars // 4)
