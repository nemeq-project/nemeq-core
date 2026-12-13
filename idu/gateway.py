"""Ядро llm-gateway.

Один вызов модели = authz → quota.reserve → провайдер → quota.commit →
audit → metrics. Никаких решений о сессии: gateway не знает, зачем вызван
промпт и что делать с ответом.

`Gateway.call` не бросает исключений: отказ возвращается как `CallResult`
с `error`, либо как `GatewayError` в поле `error`.
"""

from __future__ import annotations

import contextlib
import socket
import threading
import urllib.error
import time
import uuid
from dataclasses import dataclass, field

from .audit import AuditLog, prompt_digest
from .authz import CAPABILITY, Authorizer
from .cache import MemoryCache, ResultCache
from .config import GatewayConfig, ProviderConfig
from .errors import (
    GatewayError,
    BudgetDenied,
    IdempotencyConflict,
    LLMError,
    QatumDenied,
    QuotaExceeded,
    TimeoutUnknown,
)
from .grant import verify_grant
from .metrics import Metrics
from .providers import OpenAICompatibleProvider, ProviderReply, estimate_tokens
from .quota import QuotaStore, Usage
from .transport import Transport
from massaru.egress import (
    BudgetExceeded as EgressBudgetExceeded,
    EgressError,
    EgressGateway,
    QuotaExceeded as EgressQuotaExceeded,
    effect_id,
)


@dataclass
class CallRequest:
    agent: str
    messages: list[dict]
    provider: str
    model: str
    tools: list[dict] | None = None
    max_tokens: int | None = None
    timeout_s: float | None = None
    request_id: str = field(default_factory=lambda: f"req_{uuid.uuid4().hex[:16]}")
    idempotency_key: str | None = None
    grant_token: str | None = None
    epoch: int = 0
    runtime_generation: int = 0
    package_revision: int = 0


@dataclass
class CallResult:
    request_id: str
    agent: str
    provider: str
    model: str
    text: str = ""
    tool_calls: list = field(default_factory=list)
    finish_reason: str = "stop"
    usage: Usage = field(default_factory=Usage)
    duration_ms: int = 0
    cost_rub: float | None = None
    error: GatewayError | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    def to_dict(self) -> dict:
        payload = {
            "request_id": self.request_id,
            "agent": self.agent,
            "provider": self.provider,
            "model": self.model,
            "text": self.text,
            "tool_calls": [c.to_dict() if hasattr(c, "to_dict") else c for c in self.tool_calls],
            "finish_reason": self.finish_reason,
            "usage": self.usage.to_dict(),
            "duration_ms": self.duration_ms,
            "cost_rub": self.cost_rub,
            "ok": self.ok,
        }
        if self.error is not None:
            payload["error"] = self.error.to_dict()
        return payload


class Gateway:
    def __init__(
        self,
        config: GatewayConfig,
        *,
        authorizer: Authorizer,
        transport: Transport,
        quota: QuotaStore | None = None,
        audit: AuditLog | None = None,
        metrics: Metrics | None = None,
        cache: ResultCache | None = None,
        grant_public_key=None,
        require_grant: bool = False,
        service_id: str = "",
        fencing_token: int = 0,
        clock=time.time,
        egress: EgressGateway | None = None,
    ) -> None:
        self.config = config
        self.authorizer = authorizer
        self.transport = transport
        self.quota = quota
        self.egress = egress
        self.audit = audit or AuditLog(config.audit_path, clock=clock)
        self.metrics = metrics or Metrics()
        self.clock = clock
        self.cache = cache or MemoryCache()
        self.grant_public_key = grant_public_key
        self.require_grant = require_grant
        self.service_id = service_id
        self.fencing_token = fencing_token
        self._key_locks: dict[tuple[str, str], threading.Lock] = {}
        self._agent_locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()
        self._inflight = 0

    def _provider(self, name: str) -> tuple[ProviderConfig, OpenAICompatibleProvider]:
        cfg = self.config.provider(name)  # ConfigError здесь = ошибка конфигурации
        return cfg, OpenAICompatibleProvider(cfg, self.transport)

    def _authorized(self, agent: str, provider: str) -> bool:
        if self.authorizer.check(agent, CAPABILITY):
            return True
        # Тонкая грануляция: llm.call:<provider> разрешает только один провайдер.
        return self.authorizer.check(agent, f"{CAPABILITY}:{provider}")

    @contextlib.contextmanager
    def _agent_lock(self, agent: str):
        with self._lock:
            lock = self._agent_locks.setdefault(agent, threading.Lock())
        with lock:
            yield

    @staticmethod
    def _result_to_dict(result: CallResult) -> dict:
        payload = result.to_dict()
        if result.error is not None:
            payload["error"] = result.error.to_dict()
        return payload

    @staticmethod
    def _result_from_dict(payload: dict) -> CallResult:
        usage_raw = payload.get("usage") or {}
        result = CallResult(
            request_id=payload.get("request_id", ""),
            agent=payload.get("agent", ""),
            provider=payload.get("provider", ""),
            model=payload.get("model", ""),
            text=payload.get("text", ""),
            tool_calls=payload.get("tool_calls") or [],
            finish_reason=payload.get("finish_reason", "stop"),
            usage=Usage(
                prompt_tokens=int(usage_raw.get("prompt_tokens", 0)),
                completion_tokens=int(usage_raw.get("completion_tokens", 0)),
                reasoning_tokens=int(usage_raw.get("reasoning_tokens", 0)),
                cached_tokens=int(usage_raw.get("cached_tokens", 0)),
            ),
            duration_ms=int(payload.get("duration_ms", 0)),
            cost_rub=payload.get("cost_rub"),
        )
        error = payload.get("error")
        if isinstance(error, dict):
            result.error = GatewayError(
                code=str(error.get("code", "LLMError")),
                message=str(error.get("message", "")),
                retryable=bool(error.get("retryable", False)),
            )
        return result

    def _check_grant(self, request: CallRequest) -> GatewayError | None:
        if not self.require_grant and not request.grant_token:
            return None
        if not request.grant_token or self.grant_public_key is None:
            return QatumDenied(request.agent)
        try:
            verify_grant(
                request.grant_token,
                self.grant_public_key,
                agent=request.agent,
                model=request.model,
                provider=request.provider,
                epoch=request.epoch,
                runtime_generation=request.runtime_generation,
                service_id=self.service_id,
                fencing_token=self.fencing_token,
            )
        except GatewayError as exc:
            return exc
        return None

    @staticmethod
    def _fingerprint(request: CallRequest) -> str:
        import hashlib, json
        body = {
            "provider": request.provider,
            "model": request.model,
            "messages": request.messages,
            "tools": request.tools,
            "max_tokens": request.max_tokens,
        }
        return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def call(self, request: CallRequest) -> CallResult:
        """Авторизация → singleflight по (agent, key) → сериализация квоты агента."""
        if not self._authorized(request.agent, request.provider):
            return self._denied(request)
        grant_error = self._check_grant(request)
        if grant_error is not None:
            return self._error_result(request, grant_error, "denied")
        key = (request.agent, request.idempotency_key) if request.idempotency_key else None
        if key is None:
            with self._agent_lock(request.agent):
                return self._call_unlocked(request)
        fingerprint = self._fingerprint(request)
        with self._lock:
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            cached = self.cache.get(key)
            if cached is not None:
                cached_fp, cached_payload = cached
                if cached_fp == fingerprint:
                    if cached_payload.get("pending"):
                        return self._error_result(request, TimeoutUnknown(0), "timeout_unknown")
                    from dataclasses import replace
                    hit = replace(self._result_from_dict(cached_payload), request_id=request.request_id)
                    self.metrics.inc(
                        "nq_idu_llm_requests_total",
                        {"provider": request.provider, "model": request.model, "status": "cached"},
                    )
                    self.audit.write({
                        "request_id": request.request_id,
                        "idempotency_key": request.idempotency_key,
                        "agent": request.agent, "provider": request.provider, "model": request.model,
                        "status": "cached", "error_code": hit.error.code if hit.error else None,
                        "usage": hit.usage.to_dict(),
                        "duration_ms": 0, "cost_rub": None,
                        "prompt_sha256": prompt_digest(request.messages),
                        "tools": len(request.tools or []), "message_count": len(request.messages),
                    })
                    return hit
                return self._conflict(request)
            self.cache.put_pending(key, fingerprint)
            with self._agent_lock(request.agent):
                result = self._call_unlocked(request)
            self.cache.put(key, fingerprint, self._result_to_dict(result))
            return result

    def _conflict(self, request: CallRequest) -> CallResult:
        started = self.clock()
        result = CallResult(
            request_id=request.request_id, agent=request.agent,
            provider=request.provider, model=request.model,
        )
        result.error = IdempotencyConflict(request.idempotency_key or "")
        result.duration_ms = int((self.clock() - started) * 1000)
        self.metrics.inc(
            "nq_idu_llm_requests_total",
            {"provider": request.provider, "model": request.model, "status": "conflict"},
        )
        self.metrics.inc(
            "nq_idu_llm_errors_total",
            {"provider": request.provider, "reason": "IdempotencyConflict"},
        )
        self.audit.write({
            "request_id": request.request_id, "idempotency_key": request.idempotency_key,
            "agent": request.agent, "provider": request.provider, "model": request.model,
            "status": "conflict", "error_code": "IdempotencyConflict", "usage": result.usage.to_dict(),
            "duration_ms": result.duration_ms, "cost_rub": None,
            "prompt_sha256": prompt_digest(request.messages), "tools": len(request.tools or []),
            "message_count": len(request.messages),
        })
        return result

    def _error_result(self, request: CallRequest, error: GatewayError, status: str) -> CallResult:
        started = self.clock()
        result = CallResult(
            request_id=request.request_id, agent=request.agent,
            provider=request.provider, model=request.model,
        )
        result.error = error
        result.duration_ms = int((self.clock() - started) * 1000)
        self.metrics.inc(
            "nq_idu_llm_requests_total",
            {"provider": request.provider, "model": request.model, "status": status},
        )
        self.metrics.inc(
            "nq_idu_llm_errors_total",
            {"provider": request.provider, "reason": error.code},
        )
        self.audit.write({
            "request_id": request.request_id, "idempotency_key": request.idempotency_key,
            "agent": request.agent, "provider": request.provider, "model": request.model,
            "status": status, "error_code": error.code, "usage": result.usage.to_dict(),
            "duration_ms": result.duration_ms, "cost_rub": None,
            "prompt_sha256": prompt_digest(request.messages), "tools": len(request.tools or []),
            "message_count": len(request.messages),
        })
        return result

    def _denied(self, request: CallRequest) -> CallResult:
        started = self.clock()
        provider_cfg, _ = self._provider(request.provider)
        result = CallResult(
            request_id=request.request_id, agent=request.agent,
            provider=request.provider, model=request.model,
        )
        result.error = QatumDenied(request.agent)
        result.duration_ms = int((self.clock() - started) * 1000)
        self.metrics.inc(
            "nq_idu_llm_requests_total",
            {"provider": request.provider, "model": request.model, "status": "denied"},
        )
        self.metrics.inc(
            "nq_idu_llm_errors_total",
            {"provider": request.provider, "reason": "QatumDenied"},
        )
        self.audit.write({
            "request_id": request.request_id, "idempotency_key": request.idempotency_key,
            "agent": request.agent, "provider": request.provider, "model": request.model,
            "status": "denied", "error_code": "QatumDenied", "usage": result.usage.to_dict(),
            "duration_ms": result.duration_ms, "cost_rub": None,
            "prompt_sha256": prompt_digest(request.messages), "tools": len(request.tools or []),
            "message_count": len(request.messages),
        })
        return result

    def _call_unlocked(self, request: CallRequest) -> CallResult:
        started = self.clock()
        provider_cfg, provider = self._provider(request.provider)
        timeout_s = request.timeout_s or provider_cfg.timeout_s or self.config.default_timeout_s
        result = CallResult(
            request_id=request.request_id,
            agent=request.agent,
            provider=request.provider,
            model=request.model,
        )

        def finish(error: GatewayError | None, *, status: str, usage: Usage | None = None) -> CallResult:
            result.error = error
            result.usage = usage or Usage()
            result.duration_ms = int((self.clock() - started) * 1000)
            result.cost_rub = self._cost(provider_cfg, result.usage) if usage else None
            self.metrics.inc(
                "nq_idu_llm_requests_total",
                {"provider": request.provider, "model": request.model, "status": status},
            )
            if usage is not None:
                for kind, value in (
                    ("prompt", usage.prompt_tokens),
                    ("completion", usage.completion_tokens),
                    ("reasoning", usage.reasoning_tokens),
                    ("cached", usage.cached_tokens),
                ):
                    if value:
                        self.metrics.inc(
                            "nq_idu_llm_tokens_total",
                            {"provider": request.provider, "model": request.model, "kind": kind},
                            value,
                        )
            if error is not None:
                self.metrics.inc(
                    "nq_idu_llm_errors_total",
                    {"provider": request.provider, "reason": error.code},
                )
            self.audit.write(
                {
                    "request_id": request.request_id,
                    "idempotency_key": request.idempotency_key,
                    "agent": request.agent,
                    "provider": request.provider,
                    "model": request.model,
                    "status": status,
                    "error_code": error.code if error else None,
                    "usage": result.usage.to_dict(),
                    "duration_ms": result.duration_ms,
                    "cost_rub": result.cost_rub,
                    "prompt_sha256": prompt_digest(request.messages),
                    "tools": len(request.tools or []),
                    "message_count": len(request.messages),
                }
            )
            return result

        # 2. Лимит на вызов и квота (оценка)
        if request.max_tokens is not None and request.max_tokens > self.config.max_tokens_per_call:
            return finish(
                QuotaExceeded(request.agent, "max_tokens_per_call", 0, request.max_tokens),
                status="quota",
            )
        estimate = estimate_tokens(request.messages, request.tools) + (request.max_tokens or 0)
        if self.quota is not None:
            try:
                self.quota.reserve(request.agent, estimate)
            except QuotaExceeded as exc:
                return finish(exc, status="quota")

        # 2b. Egress-бюджет провайдера: lease → reservation (overspend-блок
        # ДО вызова). Отказ бюджета — 402, отказ квоты токенов — 429.
        lease_id = ""
        reservation = None
        if self.egress is not None:
            try:
                lease = self.egress.acquire_lease(
                    request.agent, request.provider, request.model, request.agent)
                lease_id = lease.lease_id
                reservation = self.egress.reserve(
                    lease.lease_id, estimate, self._estimate_cost(provider_cfg, estimate))
                self._audit_egress(request, "budget_reserve")
            except EgressQuotaExceeded as exc:
                self._release_lease(lease_id, request.agent)
                return finish(
                    QuotaExceeded(request.agent, "egress_tokens", 0, estimate),
                    status="quota",
                )
            except EgressBudgetExceeded as exc:
                self._release_lease(lease_id, request.agent)
                return finish(BudgetDenied(request.agent, exc.message), status="budget")
            except EgressError as exc:
                self._release_lease(lease_id, request.agent)
                return finish(
                    LLMError(502, f"egress reservation: {exc.message}", retryable=True),
                    status="error",
                )

        with self._lock:
            self._inflight += 1
            self.metrics.gauge("nq_idu_llm_in_flight", float(self._inflight))
        try:
            reply: ProviderReply = provider.complete(
                model=request.model,
                messages=request.messages,
                tools=request.tools,
                max_tokens=request.max_tokens,
                timeout_s=timeout_s,
            )
        except TimeoutError:
            self._egress_cancel(reservation)
            self._ledger(request, Usage(prompt_tokens=estimate), "timeout_unknown")
            return finish(TimeoutUnknown(timeout_s), status="timeout_unknown")
        except LLMError as exc:
            self._egress_cancel(reservation)
            self._ledger(request, Usage(), "error")
            return finish(exc, status="error")
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                self._egress_cancel(reservation)
                self._ledger(request, Usage(prompt_tokens=estimate), "timeout_unknown")
                return finish(TimeoutUnknown(timeout_s), status="timeout_unknown")
            self._egress_cancel(reservation)
            self._ledger(request, Usage(), "error")
            return finish(LLMError(502, f"transport failure: {exc}", retryable=True), status="error")
        except OSError as exc:
            self._egress_cancel(reservation)
            self._ledger(request, Usage(), "error")
            return finish(LLMError(502, f"transport failure: {exc}", retryable=True), status="error")
        finally:
            self._release_lease(lease_id, request.agent)
            with self._lock:
                self._inflight -= 1
                self.metrics.gauge("nq_idu_llm_in_flight", float(self._inflight))

        # 3. Факт
        self._ledger(request, reply.usage, "ok")
        self._egress_commit(request, reservation, provider_cfg, reply)
        result.text = reply.text
        result.tool_calls = reply.tool_calls
        result.finish_reason = reply.finish_reason
        self.metrics.observe(
            "nq_idu_llm_duration_seconds",
            max(0.0, self.clock() - started),
            {"provider": request.provider, "model": request.model},
        )
        return finish(None, status="ok", usage=reply.usage)

    def _ledger(self, request: CallRequest, usage: Usage, status: str) -> None:
        if self.quota is None:
            return
        self.quota.commit(
            {
                "ts": self.clock(),
                "request_id": request.request_id,
                "agent": request.agent,
                "provider": request.provider,
                "model": request.model,
                "status": status,
                "total_tokens": usage.total,
            }
        )

    # ── egress-бюджет (W2-2): reservation → commit, аудит заявок/списаний ──

    @staticmethod
    def _estimate_cost(cfg: ProviderConfig, tokens: int) -> float:
        """Оценка стоимости до вызова: выходная цена × оценка токенов."""
        if cfg.price_output_per_mtok is None:
            return 0.0
        return tokens / 1_000_000 * cfg.price_output_per_mtok

    def _release_lease(self, lease_id: str, owner: str) -> None:
        if not lease_id or self.egress is None:
            return
        try:
            self.egress.release_lease(lease_id, owner)
        except EgressError:
            pass  # lease уже снят reconcile/expire — не роняем вызов

    def _egress_cancel(self, reservation) -> None:
        """Отказ провайдера: резерв снимается, списания нет (без частичных эффектов)."""
        if reservation is None or self.egress is None:
            return
        try:
            self.egress.cancel_reservation(reservation.reservation_id)
        except EgressError:
            pass

    def _egress_commit(self, request: CallRequest, reservation,
                       cfg: ProviderConfig, reply: ProviderReply) -> None:
        """Фактическое списание по effect_id; повтор не списывает дважды."""
        if reservation is None or self.egress is None:
            return
        digest = self._fingerprint(request)
        effect = effect_id(
            request.agent, request.provider, request.model, digest, request.epoch)
        cost = self._cost(cfg, reply.usage) or 0.0
        self.egress.commit(
            reservation.reservation_id,
            epoch=request.epoch,
            effect=effect,
            prompt_tokens=reply.usage.prompt_tokens,
            completion_tokens=reply.usage.completion_tokens,
            cost_rub=cost,
            request_id=request.request_id,
        )
        self._audit_egress(request, "budget_commit", effect=effect)

    def _audit_egress(self, request: CallRequest, status: str,
                     effect: str | None = None) -> None:
        self.audit.write(
            {
                "request_id": request.request_id,
                "idempotency_key": request.idempotency_key,
                "agent": request.agent,
                "provider": request.provider,
                "model": request.model,
                "status": status,
                "error_code": None,
                "effect": effect,
                "usage": Usage().to_dict(),
                "duration_ms": 0,
                "cost_rub": None,
                "prompt_sha256": prompt_digest(request.messages),
                "tools": len(request.tools or []),
                "message_count": len(request.messages),
            }
        )

    @staticmethod
    def _cost(cfg: ProviderConfig, usage: Usage) -> float | None:
        if cfg.price_input_per_mtok is None and cfg.price_output_per_mtok is None:
            return None
        cost = 0.0
        if cfg.price_input_per_mtok is not None:
            billable_input = max(0, usage.prompt_tokens - usage.cached_tokens)
            cost += billable_input / 1_000_000 * cfg.price_input_per_mtok
            cost += usage.cached_tokens / 1_000_000 * cfg.price_input_per_mtok * 0.1
        if cfg.price_output_per_mtok is not None:
            cost += (
                (usage.completion_tokens + usage.reasoning_tokens)
                / 1_000_000
                * cfg.price_output_per_mtok
            )
        return round(cost, 6)


def llm_fn(gateway: Gateway, request_template: dict):
    """Адаптер для ядра: `llm_fn(messages, tools)` → reply dict.

    Ядро передаёт только сообщения и инструменты; агент, провайдер и модель
    берутся из шаблона, который назначил Massaru.
    """

    def call(messages: list[dict], tools: list[dict] | None = None) -> dict:
        request = CallRequest(
            agent=request_template["agent"],
            provider=request_template["provider"],
            model=request_template["model"],
            messages=messages,
            tools=tools,
            max_tokens=request_template.get("max_tokens"),
        )
        return gateway.call(request).to_dict()

    return call
