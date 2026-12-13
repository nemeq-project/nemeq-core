"""Control-plane API adapter for the massaru controller (store-unify).

The controller reconciles ``Epishu`` through the apiserver (control plane),
not through the MCP data-plane store.  This adapter implements the
``ControllerClient`` contract (watch/list/claim/set_observed) on top of
``nqctl.client.Client`` so the loop in ``controller.py`` is transport-agnostic:

* wire fields are camelCase (``observedGeneration``, ``resourceVersion``);
* errors are re-raised as ``MCPClientError`` with ``.status`` so the existing
  controller/serve handling works unchanged: 410 → relist, 404 → skip,
  non-MCP errors → deterministic retry cap in ``serve``;
* ``list()`` carries ``revision: 0``: the list page has no journal revision,
  and a zero cursor makes the next ``watch(fromRev=0)`` replay the whole
  journal — the correct post-restart recovery (same as a relist).

``claim`` has no server-side counterpart in the control plane; it is a GET
of the object.  The fencing ``epoch`` is supplied by the caller (default 1),
mirroring ``McpDataClient.claim``.  The full CAS token
(``"<rev>-<uid8>"``) is cached per object at claim time and replayed on
``set_observed`` — the controller only ever sees the integer ``rev``.
"""

from __future__ import annotations

from typing import Any

from nqctl.client import ApiError, Client

from .mcp_client import MCPClientError

PLURAL: str = "epishus"


class ApiDataClient:
    """ControllerClient over the control-plane HTTP API."""

    def __init__(self, api_url: str, actor: str = "massaru",
                 timeout: float = 10.0) -> None:
        if not api_url:
            raise MCPClientError(400, "invalid", "api_url is required")
        if not actor:
            raise MCPClientError(400, "invalid", "actor is required")
        self._client = Client(api_url, actor=actor, timeout=timeout)
        # name → полный CAS-токен "rev-uid8" (claim-time снимок).
        self._tokens: dict[str, str] = {}

    # ── transport ──────────────────────────────────────────────────────

    def _call(self, fn: Any, *args: Any, **kwargs: Any) -> dict:
        try:
            return fn(*args, **kwargs)
        except ApiError as exc:
            problem = exc.problem if isinstance(exc.problem, dict) else {}
            code = str(problem.get("reason") or problem.get("title") or "api_error")
            raise MCPClientError(exc.status, code, str(exc)) from exc

    # ── mapping ────────────────────────────────────────────────────────

    @staticmethod
    def _item(envelope: dict) -> dict:
        """Envelope → change-элемент контроллерного контракта."""
        meta = envelope.get("metadata") if isinstance(envelope.get("metadata"), dict) else {}
        name = str(meta.get("name", "") or "")
        generation = meta.get("generation", 0)
        if not isinstance(generation, int) or isinstance(generation, bool):
            generation = 0
        return {"id": name, "generation": generation}

    @staticmethod
    def _rv_int(envelope: dict) -> int:
        """``"42-uid8"`` → 42; нецелый/пустой токен → 0."""
        meta = envelope.get("metadata") if isinstance(envelope.get("metadata"), dict) else {}
        rv = str(meta.get("resourceVersion", "") or "")
        head = rv.split("-", 1)[0]
        return int(head) if head.isdigit() else 0

    # ── ControllerClient ───────────────────────────────────────────────

    def list(self) -> dict:
        """Снимок всех Epishu: {items: [{id, generation}], revision: 0}.

        Revision намеренно 0: страница list не несёт journal-rev, и курсор,
        сброшенный в 0, заставляет следующий watch перелить весь журнал.
        """
        page = self._call(self._client.list, PLURAL)
        items = [self._item(env) for env in page.get("items", [])
                 if isinstance(env, dict)]
        return {"items": items, "revision": 0}

    def watch(self, revision: int = 0, count: int = 100) -> dict:
        """Страница событий API → {changes: [{id, generation}], revision}.

        DELETED-события несут ``object: null`` (имя недоступно) — контроллер
        их и так пропускает, поэтому отбрасываются здесь.
        """
        page = self._call(self._client.watch, PLURAL, from_rev=revision, limit=count)
        changes: list[dict] = []
        for event in page.get("items", []):
            if not isinstance(event, dict) or event.get("type") == "DELETED":
                continue
            obj = event.get("object")
            if not isinstance(obj, dict):
                continue
            changes.append(self._item(obj))
        meta = page.get("metadata") if isinstance(page.get("metadata"), dict) else {}
        next_rev = meta.get("nextRev", revision)
        if not isinstance(next_rev, int) or isinstance(next_rev, bool):
            next_rev = revision
        return {"changes": changes, "revision": next_rev}

    def claim(self, epishu: str, generation: int, epoch: int = 1) -> dict:
        """GET объекта → {spec, status(+epoch), resourceVersion: int}.

        Контроллеру нужны spec/status/epoch/rv; CAS-токен запоминается для
        последующего set_observed.
        """
        envelope = self._call(self._client.get, PLURAL, epishu)
        meta = envelope.get("metadata") if isinstance(envelope.get("metadata"), dict) else {}
        token = str(meta.get("resourceVersion", "") or "")
        if token:
            self._tokens[epishu] = token
        status = dict(envelope.get("status") if isinstance(envelope.get("status"), dict) else {})
        status["epoch"] = epoch
        spec = envelope.get("spec") if isinstance(envelope.get("spec"), dict) else {}
        return {"spec": spec, "status": status,
                "resourceVersion": self._rv_int(envelope)}

    def set_observed(
        self, epishu: str, phase: str,
        observed_generation: int = 0, epoch: int = 0, resourceVersion: int = 1,
    ) -> dict:
        """PUT /epishus/{name}/status; camelCase на проводе.

        CAS-токен берётся из claim-кэша (полный "rev-uid8"); без него —
        голое ``str(resourceVersion)`` (server-side сверяет префикс).
        """
        token = self._tokens.get(epishu) or str(resourceVersion)
        body = {
            "status": {
                "phase": phase,
                "observedGeneration": observed_generation,
                "epoch": epoch,
            },
            "metadata": {"resourceVersion": token},
        }
        return self._call(self._client.replace_status, PLURAL, epishu, body)
