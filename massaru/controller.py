"""Massaru controller loop: watch → claim → observe → reconcile → apply (T3.1b2b)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .api_types import EpishuSpec, EpishuStatus
from .apply import ApplyResult, apply_plan
from .mcp_client import MCPClientError, McpDataClient
from .observe import observe_package
from .package_layout import layout_update_allowed, materialize_package_layout
from .reconcile import ObservedEpishu, ReconcilePlan, reconcile


class ControllerError(Exception):
    pass


log = logging.getLogger("massaru.controller")


class ControllerClient(Protocol):
    def watch(self, revision: int = 0, count: int = 100) -> dict[str, Any]: ...
    def list(self) -> dict[str, Any]: ...
    def claim(self, epishu: str, generation: int) -> dict[str, Any]: ...
    def set_observed(self, epishu: str, phase: str, **kwargs: int) -> dict[str, Any]: ...


class BadItemError(ControllerError):
    """Некорректный элемент watch/list: пропускаем, не роняя цикл."""


@dataclass
class Controller:
    client: ControllerClient
    state_root: Path
    cursor: int = 0

    def _reconcile_item(self, item: dict[str, Any]) -> ReconcilePlan:
        # watch-изменения несут epishu_id, снапшот list — id.
        name = item.get("id") or item.get("epishu_id") or item.get("name")
        if not isinstance(name, str) or not name:
            raise BadItemError("invalid epishu id")
        generation = item.get("generation")
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
            raise BadItemError(f"invalid generation for {name!r}")
        if item.get("action") == "delete":
            log.info("epishu %s delete-change; skip", name)
            return None
        try:
            claimed = self.client.claim(name, generation)
        except MCPClientError as exc:
            if exc.status == 404:
                log.info("epishu %s gone; skip", name)
                return None
            raise
        spec_data = claimed.get("spec")
        if not isinstance(spec_data, dict):
            raise ControllerError(f"claim {name!r} has no spec")
        spec = _spec_from_dict(spec_data)
        status_data = claimed.get("status") if isinstance(claimed.get("status"), dict) else {}
        status = _status_from_dict(status_data)
        if spec.package_digest:
            try:
                materialize_package_layout(
                    self.state_root, name, spec.package_digest,
                    package_revision=spec.package_revision,
                    allow_replace=layout_update_allowed(status.phase),
                )
            except Exception as exc:  # noqa: BLE001 - reconcile reports layout_missing
                log.warning("package materialization for %s failed: %s", name, exc)
        observed = ObservedEpishu(
            layout_exists=True,
            package=observe_package(self.state_root, name, spec),
        )
        plan = reconcile(name, spec, status, observed=observed,
                         state_root=self.state_root)
        epoch = status_data.get("epoch")
        if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch <= 0:
            raise ControllerError(f"claim {name!r} has no valid epoch")
        rv = claimed.get("resourceVersion")
        if not isinstance(rv, int) or isinstance(rv, bool) or rv < 1:
            raise ControllerError(f"claim {name!r} has no valid resourceVersion")
        apply_plan(name, plan, self.client, epoch=epoch, resource_version=rv,
                   generation=generation)
        if plan.error:
            log.error("FAIL reconcile %s code=%s", name, plan.error)
        return plan

    def sync(self) -> int:
        """Начальная синхронизация: list → reconcile всех объектов.

        Нужна после рестарта: watch-история в памяти новая, а объекты уже есть
        на диске и обязаны быть приведены к Ready (иначе висят в Claimed).
        """
        page = self.client.list()
        items = page.get("items", [])
        revision = page.get("revision", 0)
        if not isinstance(items, list):
            raise MCPClientError(500, "protocol", "bad list page")
        processed = 0
        for item in items:
            if not isinstance(item, dict):
                raise ControllerError("list item is not an object")
            if self._reconcile_item(item) is not None:
                processed += 1
        if isinstance(revision, int):
            self.cursor = revision
        return processed

    def run_once(self) -> int:
        try:
            page = self.client.watch(revision=self.cursor, count=100)
        except MCPClientError as exc:
            if exc.status != 410:
                raise
            page = self.client.list()
        changes = page.get("changes", page.get("items", []))
        new_rev = page.get("revision", self.cursor)
        if not isinstance(changes, list) or not isinstance(new_rev, int):
            raise MCPClientError(500, "protocol", "bad watch/list page")
        if new_rev < self.cursor:
            # История сброшена (рестарт data-plane): перечитываем list,
            # иначе persisted-объекты навсегда остаются в Claimed.
            log.info("revision reset %s -> %s; relist", self.cursor, new_rev)
            return self.sync()
        for item in changes:
            if not isinstance(item, dict):
                log.error("skip watch item: not an object")
                continue
            try:
                self._reconcile_item(item)
            except BadItemError as exc:
                # Один битый/гоночный элемент не должен ронять контроллер:
                # 07.12 serve падал 3 раза на "invalid generation" после
                # пересоздания epishu внешним агентом, а watch возвращал то же
                # изменение (cursor не двигался) до выхода по лимиту.
                log.error("skip epishu change: %s", exc)
        self.cursor = new_rev
        return len(changes)


def _spec_from_dict(data: dict[str, Any]) -> EpishuSpec:
    """Accept control-plane camelCase or model snake_case spec."""
    return EpishuSpec(
        zi_ref=str(data.get("ziRef", data.get("zi_ref", "")) or ""),
        su_ref=str(data.get("suRef", data.get("su_ref", "")) or ""),
        model=str(data.get("model", "") or ""),
        quotas=data.get("quotas") if isinstance(data.get("quotas"), dict) else {},
        kind=str(data.get("kind", "awilu") or "awilu"),
        read_only=bool(data.get("readOnly", data.get("read_only", True))),
        package_ref=str(data.get("packageRef", data.get("package_ref", "")) or ""),
        package_digest=str(data.get("packageDigest", data.get("package_digest", "")) or ""),
        package_revision=int(data.get("packageRevision", data.get("package_revision", 1)) or 1),
    )


def _status_from_dict(data: dict[str, Any]) -> EpishuStatus:
    return EpishuStatus(
        phase=str(data.get("phase", "Pending") or "Pending"),
        node=str(data.get("node", "") or ""),
        session_ref=data.get("session_ref") if isinstance(data.get("session_ref"), str) else data.get("sessionRef"),
        conditions=data.get("conditions") if isinstance(data.get("conditions"), list) else [],
        observed_generation=int(data.get("observed_generation", 0) or 0),
        layout_path=str(data.get("layout_path", "") or ""),
        package_digest=str(data.get("package_digest", "") or ""),
        package_revision=int(data.get("package_revision", 0) or 0),
        model=str(data.get("model", "") or ""),
    )
