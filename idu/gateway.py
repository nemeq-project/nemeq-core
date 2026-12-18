"""Ядро llm-gateway.

Один вызов модели = authz → quota.reserve → провайдер → quota.commit →
audit → metrics. Никаких решений о сессии: gateway не знает, зачем вызван
промпт и что делать с ответом.

`Gateway.call` не бросает исключений: отказ возвращается как `CallResult`
с `error`, либо как `GatewayError` в поле `error`.
"""

from __future__ import annotations

import contextlib
import re
import socket
import threading
import urllib.error
import time
import uuid
from dataclasses import dataclass, field

from .audit import AuditLog, prompt_digest
from .authz import CAPABILITY, Authorizer
from .cache import MemoryCache, ResultCache
from .config import ConfigError, GatewayConfig, ProviderConfig
from .effect import EffectStore, effect_id
from .epoch import EpochGate
from .errors import (
    BudgetDenied,
    GatewayError,
    IdempotencyConflict,
    LLMError,
    QatumDenied,
    QuotaExceeded,
    StaleEpoch,
    TimeoutUnknown,
)
from .grant import verify_grant
from .lease import LeaseConflict, LeaseStore
from .metrics import Metrics
from .providers import OpenAICompatibleProvider, ProviderReply, estimate_tokens
from .quota import QuotaStore, Usage
from .transport import Transport
from massaru.egress import (
    BudgetExceeded as EgressBudgetExceeded,
    Conflict as EgressConflict,
    EgressError,
    EgressGateway,
    QuotaExceeded as EgressQuotaExceeded,
    StaleEpoch as EgressStaleEpoch,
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
    attempt_id: int = 0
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


_METRIC_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
# allowlist известных агентов: произвольные regex-допустимые строки не создают
# новых рядов метрики (сводятся к "other")
_METRIC_AGENT_ALLOWLIST = frozenset({
    "selftest", "awilu", "vera", "mudu", "golem", "harness", "idu", "admin",
})


def _metric_agent(agent: object) -> str:
    """Нормализация label agent для метрик: только известные значения, иначе other."""
    if (isinstance(agent, str) and _METRIC_AGENT_RE.match(agent)
            and agent in _METRIC_AGENT_ALLOWLIST):
        return agent
    return "other"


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
        lease: LeaseStore | None = None,
        epoch_gate: EpochGate | None = None,
        effects: EffectStore | None = None,
        egress: EgressGateway | None = None,
        clock=time.time,
    ) -> None:
        self.config = config
        self.authorizer = authorizer
        self.transport = transport
        self.quota = quota
        self.audit = audit or AuditLog(config.audit_path, clock=clock)
        self.metrics = metrics or Metrics()
        self.clock = clock
        self.cache = cache or MemoryCache()
        self.grant_public_key = grant_public_key
        self.require_grant = require_grant
        self.service_id = service_id
        self.fencing_token = fencing_token
        self.lease = lease
        self.epoch_gate = epoch_gate
        self.effects = effects if effects is not None else EffectStore()
        self.egress = egress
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
        """Авторизация → квота (429/402) → дедуп → эпоха → singleflight.

        Повтор того же эффекта (awilu+provider+model+args+epoch) не
        выполняется второй раз: возвращается известный исход. Квота стоит
        ДО дедуп-кэша: повтор не должен возвращать исход в обход лимита.
        Дедуп стоит ДО проверки эпохи (как в context store): повтор со
        старым epoch получает сохранённый результат, а не 409; новый
        attempt со старым epoch отвергается отдельно. С idempotency_key
        дедуп ведёт keyed-кэш (status=cached/conflict), слой effect_id —
        для повторов без ключа.
        """
        if not self._authorized(request.agent, request.provider):
            return self._denied(request)
        grant_error = self._check_grant(request)
        if grant_error is not None:
            return self._error_result(request, grant_error, "denied")
        estimate = estimate_tokens(request.messages, request.tools) + (request.max_tokens or 0)
        deny = self._pre_dedup_deny(request, estimate)
        if deny is not None:
            return self._error_result(request, deny, "quota")
        if request.idempotency_key is not None:
            return self._execute(request)
        eid = effect_id(
            request.agent, request.provider, request.model,
            request.messages, request.tools, request.max_tokens, request.epoch,
        )
        cached = self.effects.get(eid)
        if cached is not None:
            if cached.get("pending"):
                return self._error_result(request, TimeoutUnknown(0), "timeout_unknown")
            return self._dedup_hit(request, cached)
        self.effects.put_pending(eid)
        result: CallResult | None = None
        try:
            result = self._execute(request)
        finally:
            if result is None:
                # _execute бросил исключение: pending-ключ снимаем, исходную
                # ошибку не маскируем UnboundLocalError в finally.
                self.effects.discard(eid)
            elif self._cacheable(result):
                self.effects.put(eid, self._result_to_dict(result))
            else:
                # Транзиентный отказ (квота, лиз, эпоха, провайдер): ключ
                # снимается, чтобы повтор исполнился заново.
                self.effects.discard(eid)
        assert result is not None
        return result

    @staticmethod
    def _cacheable(result: CallResult) -> bool:
        """Дедуплицируется успех и неизвестный исход (timeout).

        Ошибки провайдера и отказные состояния (квота/лиз/эпоха) не
        кэшируются: повтор должен иметь шанс исполниться.
        """
        if result.ok:
            return True
        return result.error is not None and result.error.code == "TimeoutUnknown"

    def _pre_dedup_deny(self, request: CallRequest,
                        estimate: int) -> GatewayError | None:
        """Квота 429/402 ДО дедуп-кэша: повтор не обходит лимит.

        Отказ до `effects.get`/keyed-кэша: если лимит исчерпан, повтор
        получает отказ, а не сохранённый успех.
        """
        if self.quota is not None:
            return self.quota.would_deny(request.agent, estimate)
        if self.egress is not None:
            exc = self.egress.would_deny(
                estimate, self._estimate_cost(request.provider, estimate))
            if exc is None:
                return None
            if isinstance(exc, EgressBudgetExceeded):
                return BudgetDenied(request.agent, str(exc))
            return QuotaExceeded(request.agent, "egress_tokens", 0, estimate)
        return None

    def _estimate_cost(self, provider: str, estimate: int) -> float:
        """Оценка стоимости до вызова: максимальный тариф на млн токенов."""
        try:
            cfg = self.config.provider(provider)
        except ConfigError:
            return 0.0
        rates = [r for r in (cfg.price_input_per_mtok, cfg.price_output_per_mtok) if r]
        if not rates:
            return 0.0
        return estimate / 1_000_000 * max(rates)

    def _dedup_hit(self, request: CallRequest, cached: dict) -> CallResult:
        from dataclasses import replace

        hit = replace(self._result_from_dict(cached), request_id=request.request_id)
        self.metrics.inc(
            "nq_idu_llm_requests_total",
            {"agent": _metric_agent(request.agent), "provider": request.provider, "model": request.model, "status": "dedup"},
        )
        self.audit.write({
            "request_id": request.request_id,
            "idempotency_key": request.idempotency_key,
            "agent": request.agent, "provider": request.provider, "model": request.model,
            "status": "dedup", "error_code": hit.error.code if hit.error else None,
            "usage": hit.usage.to_dict(),
            "duration_ms": 0, "cost_rub": None,
            "prompt_sha256": prompt_digest(request.messages),
            "tools": len(request.tools or []), "message_count": len(request.messages),
        })
        return hit

    def _guarded_call(self, request: CallRequest) -> CallResult:
        """Проверка эпохи перед новым attempt: старый epoch → 409."""
        if self.epoch_gate is not None:
            try:
                self.epoch_gate.check(request.agent, request.epoch)
            except StaleEpoch as exc:
                return self._error_result(request, exc, "stale_epoch")
        return self._call_unlocked(request)

    def _execute(self, request: CallRequest) -> CallResult:
        key = (request.agent, request.idempotency_key) if request.idempotency_key else None
        if key is None:
            with self._agent_lock(request.agent):
                return self._guarded_call(request)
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
                        {"agent": _metric_agent(request.agent), "provider": request.provider, "model": request.model, "status": "cached"},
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
                result = self._guarded_call(request)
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
            {"agent": _metric_agent(request.agent), "provider": request.provider, "model": request.model, "status": "conflict"},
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
            {"agent": _metric_agent(request.agent), "provider": request.provider, "model": request.model, "status": status},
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
            {"agent": _metric_agent(request.agent), "provider": request.provider, "model": request.model, "status": "denied"},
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
                {"agent": _metric_agent(request.agent), "provider": request.provider, "model": request.model, "status": status},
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

        # 2. Лимит на вызов и квота (оценка): резерв до вызова
        if request.max_tokens is not None and request.max_tokens > self.config.max_tokens_per_call:
            return finish(
                QuotaExceeded(request.agent, "max_tokens_per_call", 0, request.max_tokens),
                status="quota",
            )
        estimate = estimate_tokens(request.messages, request.tools) + (request.max_tokens or 0)
        reservation = None
        if self.quota is not None:
            try:
                reservation = self.quota.reserve(
                    request.agent,
                    estimate,
                    ttl=timeout_s,
                    call_id=request.request_id,
                    attempt_id=request.attempt_id,
                )
            except GatewayError as exc:
                return finish(exc, status="quota")

        # egress (W2-2): lease + reservation ДО вызова провайдера.
        # Бюджет (402 BudgetDenied) — до вызова; лиз снимается в finally.
        egress_lease = None
        egress_reservation = None
        if self.egress is not None:
            try:
                egress_lease = self.egress.acquire_lease(
                    request.agent, request.provider, request.model,
                    request.agent, ttl_s=self.config.lease_ttl_s,
                )
            except EgressConflict as exc:
                self._abort_reservation(reservation)
                return finish(
                    LeaseConflict(request.provider, request.model,
                                  str(exc.detail.get("owner") or "?")),
                    status="lease",
                )
            try:
                egress_reservation = self.egress.reserve(
                    egress_lease.lease_id, estimate,
                    self._estimate_cost(request.provider, estimate),
                )
            except EgressQuotaExceeded:
                self._abort_reservation(reservation)
                self._release_egress(egress_lease, None)
                return finish(
                    QuotaExceeded(request.agent, "egress_tokens", 0, estimate),
                    status="quota",
                )
            except EgressBudgetExceeded as exc:
                self._abort_reservation(reservation)
                self._release_egress(egress_lease, None)
                return finish(BudgetDenied(request.agent, str(exc)),
                              status="budget")

        # Лиз на пару (provider, model): пока жив, чужой awilu не пройдёт.
        lease = None
        if self.lease is not None:
            try:
                lease = self.lease.acquire(
                    request.agent, request.provider, request.model,
                    ttl=self.config.lease_ttl_s,
                )
            except LeaseConflict as exc:
                self._abort_reservation(reservation)
                return finish(exc, status="lease")

        try:
            if reservation is not None:
                try:
                    self.quota.mark_sent(reservation.reservation_id)
                except GatewayError as exc:
                    self._abort_reservation(reservation)
                    return finish(exc, status="quota")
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
                # Исход неизвестен и mark_sent уже был: слот не освобождаем
                # (резерв дойдёт до unknown по TTL/reconcile), ложный факт
                # в ledger не пишем. Это консервативно и durable.
                return finish(TimeoutUnknown(timeout_s), status="timeout_unknown")
            except LLMError as exc:
                self._quota_commit(
                    reservation, Usage(), outcome="failed",
                    egress_call_id=egress_reservation.reservation_id
                    if egress_reservation is not None else None,
                )
                return finish(exc, status="error")
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                    return finish(TimeoutUnknown(timeout_s), status="timeout_unknown")
                self._quota_commit(
                    reservation, Usage(), outcome="failed",
                    egress_call_id=egress_reservation.reservation_id
                    if egress_reservation is not None else None,
                )
                return finish(LLMError(502, f"transport failure: {exc}", retryable=True), status="error")
            except OSError as exc:
                self._quota_commit(
                    reservation, Usage(), outcome="failed",
                    egress_call_id=egress_reservation.reservation_id
                    if egress_reservation is not None else None,
                )
                return finish(LLMError(502, f"transport failure: {exc}", retryable=True), status="error")
            else:
                # egress: факт коммитится ДО снятия резерва/лиза (finally).
                if egress_reservation is not None:
                    ledger_error = self._egress_commit(
                        request, provider_cfg, egress_reservation, reply.usage)
                    if ledger_error is not None:
                        return finish(ledger_error, status="ledger")
            finally:
                with self._lock:
                    self._inflight -= 1
                    self.metrics.gauge("nq_idu_llm_in_flight", float(self._inflight))
                # Лиз и резерв egress снимаются в любом исходе: иначе
                # следующий вызов получает "lease already held".
                self._release_egress(egress_lease, egress_reservation)

            # 3. Факт: резерв закрывается фактическим расходом (единый ledger)
            self._quota_commit(
                reservation, reply.usage,
                cost=self._cost(provider_cfg, reply.usage) or 0.0,
                egress_call_id=egress_reservation.reservation_id
                if egress_reservation is not None else None,
            )
            result.text = reply.text
            result.tool_calls = reply.tool_calls
            result.finish_reason = reply.finish_reason
            self.metrics.observe(
                "nq_idu_llm_duration_seconds",
                max(0.0, self.clock() - started),
                {"provider": request.provider, "model": request.model},
            )
            return finish(None, status="ok", usage=reply.usage)
        finally:
            if lease is not None:
                self.lease.release(lease.lease_id)

    def _quota_commit(self, reservation, usage: Usage, *,
                      outcome: str | None = None, cost: float = 0.0,
                      egress_call_id: str | None = None) -> None:
        """Факт/отказ в единый Hisabu ledger (не роняет уже выполненный вызов).

        `outcome=None` для успеха: Hisabu сам отличит обычный commit от
        позднего (reconciled) после TTL.
        """
        if reservation is None or self.quota is None:
            return
        try:
            self.quota.commit(
                reservation.reservation_id,
                usage=usage,
                outcome=outcome,
                cost=cost,
                egress_call_id=egress_call_id,
            )
        except GatewayError:
            pass

    def _abort_reservation(self, reservation) -> None:
        if reservation is None or self.quota is None:
            return
        try:
            self.quota.abort(reservation.reservation_id)
        except GatewayError:
            pass

    def _release_egress(self, lease, reservation) -> None:
        """Снять резерв (если ещё активен) и лиз — в любом исходе вызова."""
        if reservation is not None:
            try:
                self.egress.cancel_reservation(reservation.reservation_id)
            except EgressError:
                pass
        if lease is not None:
            try:
                self.egress.release_lease(lease.lease_id, lease.owner)
            except EgressError:
                pass

    def _egress_commit(self, request: CallRequest, provider_cfg: ProviderConfig,
                       reservation, usage: Usage) -> GatewayError | None:
        """Факт в egress-ledger: commit(reservation, epoch, effect_id, токены, cost).

        Повторный effect не списывается дважды (dedup внутри egress).
        """
        eid = effect_id(
            request.agent, request.provider, request.model,
            request.messages, request.tools, request.max_tokens, request.epoch,
        )
        try:
            self.egress.commit(
                reservation.reservation_id,
                epoch=request.epoch,
                effect=eid,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_rub=self._cost(provider_cfg, usage) or 0.0,
                request_id=request.request_id,
            )
        except EgressStaleEpoch:
            return StaleEpoch(request.epoch)
        except EgressError as exc:
            return GatewayError("EgressCommitFailed", str(exc))
        return None

    def _close_reservation(self, reservation, tokens: int | None = None) -> None:
        """Легаси-обёртка: без tokens — abort, с tokens — commit оценки.

        В новом потоке не используется (факт пишет `_quota_commit`), но
        оставлена для внешних вызывающих и тестов совместимости.
        """
        if reservation is None or self.quota is None:
            return
        if tokens is None:
            self._abort_reservation(reservation)
            return
        try:
            self.quota.commit(
                reservation.reservation_id,
                usage=Usage(prompt_tokens=tokens),
                outcome="reconciled",
            )
        except GatewayError:
            pass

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
