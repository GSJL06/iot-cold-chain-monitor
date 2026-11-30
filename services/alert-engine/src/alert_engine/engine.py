"""Orquestación de un tick del motor de alertas: evaluación en BD y envío de avisos."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, TypeVar

from alert_engine.config import RulesConfig
from alert_engine.logs import JsonLogger
from alert_engine.notify import (
    AlertView,
    Notification,
    NotificationKind,
    Notifier,
    NotifyError,
    format_message,
    pending_notifications,
)
from alert_engine.rules import Facts, evaluate_device

AlertRow = AlertView
_T = TypeVar("_T")
_RETRY_BACKOFF_S = 60
_R02_PROBABLE_CAUSE_WINDOW_MIN = 10


class Store(Protocol):
    """Operaciones de persistencia dentro de una única transacción."""

    def try_lock(self) -> bool:
        """Intenta tomar el candado consultivo de evaluación."""

    def load_facts(self, now: datetime) -> list[Facts]:
        """Carga una fila de hechos por cada dispositivo visible en now."""

    def load_active_alerts(self) -> list[AlertView]:
        """Carga todas las alertas no resueltas."""

    def has_recent_alert(self, device_id: str, rule_id: str, since: datetime) -> bool:
        """Indica si el dispositivo abrió rule_id desde since."""

    def open_alert(
        self,
        device_id: str,
        rule_id: str,
        severity: str,
        opened_at: datetime,
        context: dict[str, Any],
    ) -> int | None:
        """Inserta una alerta OPEN o devuelve None si ya existía una activa."""

    def escalate_alert(
        self,
        alert_id: int,
        severity: str,
        context_patch: dict[str, Any],
    ) -> None:
        """Sube la severidad, reactiva a OPEN si había ACK y mezcla context_patch."""

    def resolve_alert(self, alert_id: int, resolved_at: datetime) -> None:
        """Marca la alerta como RESOLVED con marca temporal resolved_at."""

    def load_notification_candidates(self, now: datetime, window_s: float) -> list[AlertView]:
        """Carga alertas activas y resueltas dentro de la ventana de notificación."""

    def mark_notified(
        self,
        alert_id: int,
        now: datetime,
        context_patch: dict[str, Any],
    ) -> None:
        """Actualiza last_notified_at y mezcla context_patch tras un envío correcto."""


class Db(Protocol):
    """Abstracción de base de datos que ejecuta bloques transaccionales."""

    def run(self, fn: Callable[[Store], _T]) -> _T:
        """Ejecuta fn dentro de una transacción y confirma al regresar."""


@dataclass(frozen=True)
class TickResult:
    """Resumen de acciones de ciclo de vida y notificaciones de un tick."""

    opened: int = 0
    escalated: int = 0
    resolved: int = 0
    notified: int = 0
    failed: int = 0
    lock_busy: bool = False


def _format_utc(dt: datetime) -> str:
    """Formatea un datetime como ISO-8601 UTC sin milisegundos y con sufijo Z."""
    dt_utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return dt_utc.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_context(facts: Facts, rule_id: str, probable_cause: bool) -> dict[str, Any]:
    """Construye el diccionario JSON-serializable de contexto según la sección 6."""
    context: dict[str, Any] = {
        "site_id": facts.site_id,
        "site_name": facts.site_name,
        "device_label": facts.label,
        "storage_class": facts.storage_class,
        "temp_c": float(facts.temp_c),
        "min_c": float(facts.min_c),
        "max_c": float(facts.max_c),
        "rssi_dbm": int(facts.rssi_dbm),
        "battery_pct": float(facts.battery_pct),
        "on_backup_power": bool(facts.on_backup_power),
        "last_seen": _format_utc(facts.latest_received_at),
    }
    if rule_id == "R01":
        oor_min = (
            0.0
            if facts.oor_since is None
            else round((facts.latest_ts - facts.oor_since).total_seconds() / 60.0, 1)
        )
        context["minutes_out_of_range"] = oor_min
        if probable_cause:
            context["probable_cause"] = "door_open_or_load"
    elif rule_id == "R03":
        context["silence_s"] = round(float(facts.silence_s), 1)
    elif rule_id == "R05":
        backup_min = (
            0.0
            if facts.backup_since is None
            else round((facts.latest_ts - facts.backup_since).total_seconds() / 60.0, 1)
        )
        context["minutes_on_backup"] = backup_min
    elif rule_id == "R06":
        context["rssi_avg5"] = None if facts.rssi_avg5 is None else round(float(facts.rssi_avg5), 2)
    return context


class Engine:
    """Motor de evaluación de reglas y despacho de notificaciones por tick."""

    def __init__(
        self,
        db: Db,
        notifier: Notifier,
        cfg: RulesConfig,
        logger: JsonLogger,
    ) -> None:
        """Inicializa el motor con dependencias inyectadas y estado de backoff en memoria."""
        self._db = db
        self._notifier = notifier
        self._cfg = cfg
        self._logger = logger
        self._backoff: dict[tuple[int, NotificationKind], datetime] = {}

    def tick(self, now: datetime) -> TickResult:
        """Ejecuta evaluación transaccional y posterior envío de avisos fuera del candado."""
        opened, escalated, resolved, lock_busy = self._db.run(
            lambda store: self._evaluate_phase(store, now)
        )
        if lock_busy:
            return TickResult(lock_busy=True)

        notified, failed = self._notify_phase(now)
        return TickResult(
            opened=opened,
            escalated=escalated,
            resolved=resolved,
            notified=notified,
            failed=failed,
            lock_busy=False,
        )

    def _evaluate_phase(self, store: Store, now: datetime) -> tuple[int, int, int, bool]:
        """Fase 1 transaccional: candado, lectura de hechos, decisiones y escritura en alerts."""
        if not store.try_lock():
            self._logger.info("lock_busy")
            return 0, 0, 0, True

        facts_list = sorted(store.load_facts(now), key=lambda f: f.device_id)
        active_alerts = store.load_active_alerts()

        active_sev_by_device: dict[str, dict[str, str]] = {}
        active_by_key: dict[tuple[str, str], AlertView] = {}
        for alert in active_alerts:
            active_sev_by_device.setdefault(alert.device_id, {})[alert.rule_id] = alert.severity
            active_by_key[(alert.device_id, alert.rule_id)] = alert

        opened = 0
        escalated = 0
        resolved = 0

        for facts in facts_list:
            device_active = active_sev_by_device.get(facts.device_id, {})
            decisions = evaluate_device(facts, device_active, self._cfg)
            for rule_id, decision in decisions:
                if decision.action == "open":
                    if decision.severity is None:
                        continue
                    probable = False
                    if rule_id == "R01":
                        since = now - timedelta(minutes=_R02_PROBABLE_CAUSE_WINDOW_MIN)
                        probable = store.has_recent_alert(facts.device_id, "R02", since)
                    context = build_context(facts, rule_id, probable)
                    new_id = store.open_alert(
                        facts.device_id, rule_id, decision.severity, now, context
                    )
                    if new_id is not None:
                        opened += 1
                        self._logger.info(
                            "alert_opened",
                            device_id=facts.device_id,
                            rule_id=rule_id,
                            severity=decision.severity,
                        )
                elif decision.action == "escalate":
                    if decision.severity is None:
                        continue
                    existing = active_by_key[(facts.device_id, rule_id)]
                    probable = (
                        rule_id == "R01"
                        and existing.context.get("probable_cause") == "door_open_or_load"
                    )
                    context_patch = build_context(facts, rule_id, probable)
                    store.escalate_alert(existing.alert_id, decision.severity, context_patch)
                    escalated += 1
                    self._logger.info(
                        "alert_escalated",
                        device_id=facts.device_id,
                        rule_id=rule_id,
                        severity=decision.severity,
                    )
                elif decision.action == "resolve":
                    existing = active_by_key[(facts.device_id, rule_id)]
                    store.resolve_alert(existing.alert_id, now)
                    resolved += 1
                    self._logger.info(
                        "alert_resolved",
                        device_id=facts.device_id,
                        rule_id=rule_id,
                        severity=existing.severity,
                    )

        return opened, escalated, resolved, False

    def _notify_phase(self, now: datetime) -> tuple[int, int]:
        """Fase 2 fuera de la transacción inicial: envío de avisos y marcado de éxito."""
        candidates = self._db.run(
            lambda store: store.load_notification_candidates(now, self._cfg.resolved_window_s)
        )
        pending = pending_notifications(candidates, now, self._cfg)

        notified = 0
        failed = 0
        for alert, kind in pending:
            backoff_key = (alert.alert_id, kind)
            retry_at = self._backoff.get(backoff_key)
            if retry_at is not None and now < retry_at:
                continue

            notification = Notification(
                alert_id=alert.alert_id,
                kind=kind,
                severity=alert.severity,
                text=format_message(kind, alert, now),
            )
            try:
                self._notifier.send(notification)
            except NotifyError as exc:
                failed += 1
                self._backoff[backoff_key] = now + timedelta(seconds=_RETRY_BACKOFF_S)
                self._logger.warning(
                    "notification_failed",
                    alert_id=alert.alert_id,
                    kind=kind,
                    error=str(exc),
                )
                continue

            self._backoff.pop(backoff_key, None)
            context_patch = _notified_context_patch(kind, alert.severity)
            self._db.run(
                lambda store, aid=alert.alert_id, p=context_patch: store.mark_notified(aid, now, p)
            )
            notified += 1

        return notified, failed


def _notified_context_patch(kind: NotificationKind, severity: str) -> dict[str, Any]:
    """Calcula las claves de context que deben anotarse tras enviar el aviso."""
    if kind in ("opened", "escalated"):
        return {"notified_severity": severity}
    if kind == "resolved":
        return {"resolved_notified": True}
    return {}
