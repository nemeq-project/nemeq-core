"""Логика Mudu: профиль → выбор модели → атомарные вызовы Idu → trace.

Границы:
  * цепочку исполняет Mudu, Idu получает атомарный `/v1/call` на шаг;
  * fallback — только при явном отказе до исполнения;
  * timeout → `unknown`, без слепого повтора;
  * trace не содержит prompt/response и chain-of-thought.
"""

from __future__ import annotations

import time
import uuid

from .catalog import Selection, choose
from .client import IduClient, IduError, IduTimeout
from .config import MuduConfig, Profile, Step

# Отказы «до исполнения» — допустим fallback на следующего кандидата.
_FALLBACK_CODES = {
    "QatumDenied",
    "QuotaExceeded",
    "UnknownProvider",
    "ProviderUnavailable",
    "ModelNotFound",
}

_VERIFY_SYSTEM = (
    "Ты — проверяющий. Оцени ответ по критерию и верни ровно одну строку: "
    "PASS или FAIL: <краткая причина>. Не добавляй ничего другого."
)


class Mudu:
    def __init__(self, config: MuduConfig, client: IduClient, *, clock=time.time) -> None:
        self.config = config
        self.client = client
        self.clock = clock

    # ── public ───────────────────────────────────────────────────────────────

    def turn(self, payload: dict) -> tuple[int, dict]:
        """Возвращает (http_status, body). Ошибки контракта — 4xx, сбой — 5xx."""
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            return 400, {"code": "BadRequest", "message": "messages must be a non-empty list"}

        request_id = str(payload.get("request_id") or f"req_{uuid.uuid4().hex[:16]}")
        idem = payload.get("idempotency_key")
        initiator = payload.get("initiator")
        agent = payload.get("agent")
        if agent is not None and (not isinstance(agent, str) or not agent):
            return 400, {"code": "BadRequest", "message": "agent must be a non-empty string"}
        budget = payload.get("budget") or {}
        allow = payload.get("allow") or {}
        allow_models = [str(m) for m in allow.get("models", ())]
        max_tokens = int(budget.get("max_tokens") or payload.get("max_tokens") or 1024)
        budget_rub = budget.get("rub")
        budget_rub = float(budget_rub) if budget_rub is not None else None
        deadline_s = float(budget.get("seconds", 120.0))

        profile_ref = payload.get("profile") or {}
        name = profile_ref.get("name") or self.config.default_profile
        try:
            profile = self.config.profile(name)
        except Exception:
            return 404, {"code": "ProfileNotFound", "message": f"unknown profile: {name}"}
        version = profile_ref.get("version")
        if version is not None and int(version) != profile.version:
            return 409, {
                "code": "ProfileVersionMismatch",
                "message": f"profile {profile.name}: requested v{version}, active v{profile.version}",
            }

        prompt_tokens = _estimate_prompt_tokens(messages)
        deadline = self.clock() + deadline_s
        trace = {
            "request_id": request_id,
            "profile": profile.to_dict(),
            "steps": [],
        }

        text = ""
        status = "ok"
        for step in profile.steps:
            if self.clock() > deadline:
                status = "unknown"
                trace["error"] = "deadline exceeded"
                break
            result = self._run_step(
                step,
                messages=messages,
                text=text,
                profile=profile,
                allow_models=allow_models,
                budget_rub=budget_rub,
                prompt_tokens=prompt_tokens,
                max_tokens=max_tokens,
                request_id=request_id,
                idem=idem,
                initiator=initiator,
                agent=agent,
                deadline=deadline,
            )
            trace["steps"].append(result["trace"])
            if result["status"] == "ok":
                text = result["text"]
                continue
            status = result["status"]
            trace["error"] = result.get("error")
            break

        trace["status"] = status
        if status == "unknown":
            return 504, {"text": text, "status": status, "trace": trace}
        if status != "ok":
            return 502, {"text": text, "status": status, "trace": trace}
        return 200, {"text": text, "status": status, "trace": trace}

    # ── steps ────────────────────────────────────────────────────────────────

    def _run_step(
        self,
        step: Step,
        *,
        messages: list[dict],
        text: str,
        profile: Profile,
        allow_models: list[str],
        budget_rub: float | None,
        prompt_tokens: int,
        max_tokens: int,
        request_id: str,
        idem: str | None,
        initiator: str | None,
        agent: str | None = None,
        deadline: float,
    ) -> dict:
        candidates = choose(
            self.config.models_enabled(),
            step,
            allow_models=allow_models,
            budget_rub=budget_rub,
            prompt_tokens=prompt_tokens,
            max_tokens=max_tokens,
        )
        if not candidates:
            return {
                "status": "failed",
                "text": text,
                "error": "NoModelCandidates",
                "trace": _step_trace(step, "failed", reason="no candidates"),
            }

        attempts = []
        for candidate in candidates:
            if self.clock() > deadline:
                return {
                    "status": "unknown",
                    "text": text,
                    "error": "deadline exceeded",
                    "trace": _step_trace(step, "unknown", reason="deadline", attempts=attempts),
                }
            step_messages = self._step_messages(step, messages, text)
            started = self.clock()
            latency_ms = 0
            try:
                reply = self.client.call(
                    provider=candidate.model.provider,
                    model=candidate.model.model,
                    messages=step_messages,
                    idempotency_key=_effect_id(request_id, step.id, idem),
                    initiator=initiator,
                    agent=agent,
                    max_tokens=max_tokens,
                )
                latency_ms = int((self.clock() - started) * 1000)
            except IduTimeout as exc:
                latency_ms = int((self.clock() - started) * 1000)
                attempts.append({"model": candidate.model.key, "status": "unknown", "code": exc.code})
                return {
                    "status": "unknown",
                    "text": text,
                    "error": exc.code,
                    "trace": _step_trace(
                        step, "unknown", selection=candidate, latency_ms=latency_ms, attempts=attempts
                    ),
                }
            except IduError as exc:
                latency_ms = int((self.clock() - started) * 1000)
                attempts.append({"model": candidate.model.key, "status": "failed", "code": exc.code})
                if exc.status == 429 or (500 <= exc.status < 600):
                    return {
                        "status": "failed",
                        "text": text,
                        "error": exc.code,
                        "trace": _step_trace(
                            step, "failed", selection=candidate, latency_ms=latency_ms, attempts=attempts
                        ),
                    }
                continue  # явный отказ до исполнения → следующий кандидат

            actual_text = str(reply.get("text") or "")
            ok = bool(reply.get("ok", True))
            usage = reply.get("usage") or {}
            step_trace = _step_trace(
                step,
                "ok" if ok else "failed",
                selection=candidate,
                latency_ms=latency_ms,
                attempts=attempts,
            )
            step_trace["actual"] = {
                "provider": reply.get("provider", candidate.model.provider),
                "model": reply.get("model", candidate.model.model),
            }
            step_trace["tokens"] = int(usage.get("total_tokens") or 0)
            step_trace["cost_rub"] = reply.get("cost_rub")
            if not ok:
                return {"status": "failed", "text": text, "error": "IduRejected", "trace": step_trace}

            if step.kind == "verify":
                verdict = _parse_verdict(actual_text)
                step_trace["verdict"] = verdict
                if verdict == "FAIL" and step.on_fail == "reject":
                    return {"status": "failed", "text": text, "error": "VerifyRejected", "trace": step_trace}
                if verdict == "FAIL" and step.on_fail == "repair":
                    return {
                        "status": "ok",
                        "text": actual_text,
                        "trace": step_trace,
                    }
                return {"status": "ok", "text": text or actual_text, "trace": step_trace}

            return {"status": "ok", "text": actual_text, "trace": step_trace}

        return {
            "status": "failed",
            "text": text,
            "error": "AllCandidatesFailed",
            "trace": _step_trace(step, "failed", reason="all candidates failed", attempts=attempts),
        }

    @staticmethod
    def _step_messages(step: Step, messages: list[dict], previous: str) -> list[dict]:
        if step.kind == "verify":
            return [
                {"role": "system", "content": _VERIFY_SYSTEM},
                {
                    "role": "user",
                    "content": f"Ответ для проверки:\n{previous}",
                },
            ]
        return messages


def _effect_id(request_id: str, step_id: str, idem: str | None) -> str:
    base = idem or request_id
    return f"{base}:{step_id}"


def _step_trace(
    step: Step,
    status: str,
    *,
    selection: Selection | None = None,
    reason: str | None = None,
    latency_ms: int = 0,
    attempts: list[dict] | None = None,
) -> dict:
    trace = {
        "id": step.id,
        "kind": step.kind,
        "status": status,
        "latency_ms": latency_ms,
    }
    if selection is not None:
        trace["selected"] = selection.to_dict()
    if reason:
        trace["reason"] = reason
    if attempts:
        trace["attempts"] = attempts
    return trace


def _parse_verdict(text: str) -> str:
    upper = text.strip().upper()
    if upper.startswith("PASS"):
        return "PASS"
    if upper.startswith("FAIL"):
        return "FAIL"
    return "UNKNOWN"


def _estimate_prompt_tokens(messages: list[dict]) -> int:
    chars = 0
    for message in messages:
        content = message.get("content")
        chars += len(content) if isinstance(content, str) else len(str(content or ""))
    return max(1, chars // 4)
