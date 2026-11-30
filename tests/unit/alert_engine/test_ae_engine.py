"""Pruebas unitarias del motor (Engine) con almacén en memoria y reloj simulado."""

import io
import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

import httpx
import pytest
from alert_engine.config import RulesConfig, load_rules
from alert_engine.engine import Engine
from alert_engine.logs import JsonLogger
from alert_engine.notify import (
    AlertState,
    AlertView,
    LogNotifier,
    Notification,
    NotifyError,
    TelegramNotifier,
)
from alert_engine.rules import Facts

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_RULES_PATH = REPO_ROOT / "config" / "storage_classes.yaml"
T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
_T = TypeVar("_T")


@pytest.fixture(scope="module")
def cfg() -> RulesConfig:
    """Carga las reglas reales del repositorio."""
    return load_rules(REAL_RULES_PATH)


def _make_facts(now: datetime, **overrides: Any) -> Facts:
    """Construye Facts frescos y normales alineados con now."""
    defaults: dict[str, Any] = {
        "device_id": "SIM-HA-001",
        "site_id": "hosp-a",
        "site_name": "Hospital A (sintético)",
        "label": "Nevera vacunas 1",
        "storage_class": "REFRIGERATED",
        "min_c": 2.0,
        "max_c": 8.0,
        "latest_ts": now - timedelta(seconds=10),
        "latest_received_at": now - timedelta(seconds=10),
        "temp_c": 5.0,
        "battery_pct": 100.0,
        "rssi_dbm": -70,
        "on_backup_power": False,
        "silence_s": 10.0,
        "oor_since": None,
        "in_range_n": 0,
        "rate_n": 0,
        "since_gap_n": 0,
        "backup_since": None,
        "no_backup_n": 0,
        "rssi_avg5": -70.0,
        "n5": 5,
    }
    defaults.update(overrides)
    return Facts(**defaults)


@dataclass
class _StoredAlert:
    """Registro mutable interno de FakeDb simulando la tabla alerts."""

    alert_id: int
    device_id: str
    rule_id: str
    severity: str
    state: AlertState
    opened_at: datetime
    acked_at: datetime | None = None
    resolved_at: datetime | None = None
    last_notified_at: datetime | None = None
    context: dict[str, Any] = field(default_factory=dict)

    def to_view(self) -> AlertView:
        """Convierte la fila interna a una vista inmutable AlertView."""
        return AlertView(
            alert_id=self.alert_id,
            device_id=self.device_id,
            rule_id=self.rule_id,
            severity=self.severity,
            state=self.state,
            opened_at=self.opened_at,
            acked_at=self.acked_at,
            resolved_at=self.resolved_at,
            last_notified_at=self.last_notified_at,
            context=dict(self.context),
        )


class FakeDb:
    """Implementación en memoria de Db/Store con identidad y restricción de unicidad."""

    def __init__(self) -> None:
        self.facts: list[Facts] = []
        self.lock_available = True
        self.alerts: dict[int, _StoredAlert] = {}
        self.next_id = 1
        self.writes = 0
        self.load_facts_calls = 0

    def run(self, fn: Callable[["FakeStore"], _T]) -> _T:
        """Ejecuta la función sobre una vista de almacén en memoria."""
        return fn(FakeStore(self))

    def ack(self, alert_id: int, acked_at: datetime) -> None:
        """Simula un ACK por API sobre una alerta abierta."""
        row = self.alerts[alert_id]
        row.state = "ACKNOWLEDGED"
        row.acked_at = acked_at


class FakeStore:
    """Adaptador Store respaldado por FakeDb."""

    def __init__(self, db: FakeDb) -> None:
        self._db = db

    def try_lock(self) -> bool:
        return self._db.lock_available

    def load_facts(self, now: datetime) -> list[Facts]:
        self._db.load_facts_calls += 1
        return list(self._db.facts)

    def load_active_alerts(self) -> list[AlertView]:
        return [
            row.to_view()
            for row in sorted(self._db.alerts.values(), key=lambda r: r.alert_id)
            if row.state != "RESOLVED"
        ]

    def has_recent_alert(self, device_id: str, rule_id: str, since: datetime) -> bool:
        return any(
            row.device_id == device_id and row.rule_id == rule_id and row.opened_at >= since
            for row in self._db.alerts.values()
        )

    def open_alert(
        self,
        device_id: str,
        rule_id: str,
        severity: str,
        opened_at: datetime,
        context: dict[str, Any],
    ) -> int | None:
        # Aplica el índice único parcial alerts_one_active_per_rule.
        for row in self._db.alerts.values():
            if row.device_id == device_id and row.rule_id == rule_id and row.state != "RESOLVED":
                return None
        alert_id = self._db.next_id
        self._db.next_id += 1
        self._db.alerts[alert_id] = _StoredAlert(
            alert_id=alert_id,
            device_id=device_id,
            rule_id=rule_id,
            severity=severity,
            state="OPEN",
            opened_at=opened_at,
            context=dict(context),
        )
        self._db.writes += 1
        return alert_id

    def escalate_alert(
        self,
        alert_id: int,
        severity: str,
        context_patch: dict[str, Any],
    ) -> None:
        row = self._db.alerts[alert_id]
        if row.state == "RESOLVED":
            return
        row.severity = severity
        row.state = "OPEN"
        row.acked_at = None
        row.context.update(context_patch)
        self._db.writes += 1

    def resolve_alert(self, alert_id: int, resolved_at: datetime) -> None:
        row = self._db.alerts[alert_id]
        if row.state == "RESOLVED":
            return
        row.state = "RESOLVED"
        row.resolved_at = resolved_at
        self._db.writes += 1

    def load_notification_candidates(self, now: datetime, window_s: float) -> list[AlertView]:
        result: list[AlertView] = []
        for row in sorted(self._db.alerts.values(), key=lambda r: r.alert_id):
            if row.state != "RESOLVED":
                result.append(row.to_view())
            elif (
                row.resolved_at is not None and (now - row.resolved_at).total_seconds() <= window_s
            ):
                result.append(row.to_view())
        return result

    def mark_notified(
        self,
        alert_id: int,
        now: datetime,
        context_patch: dict[str, Any],
    ) -> None:
        row = self._db.alerts[alert_id]
        row.last_notified_at = now
        row.context.update(context_patch)
        self._db.writes += 1


def _parse_logs(buf: io.StringIO) -> list[dict[str, Any]]:
    """Parsea las líneas JSON emitidas en el flujo del logger."""
    return [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]


def test_engine_open_escalate_resolve_and_ack_reset(cfg: RulesConfig):
    """Abre WARNING, ACK detiene recordatorio, escalada anula ACK a OPEN y luego resuelve."""
    db = FakeDb()
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: T0)
    engine = Engine(db=db, notifier=LogNotifier(logger), cfg=cfg, logger=logger)

    # Tick 1: abre R01 WARNING (300 s fuera de rango)
    db.facts = [_make_facts(T0, temp_c=10.5, oor_since=T0 - timedelta(seconds=310))]
    res1 = engine.tick(T0)
    assert (res1.opened, res1.escalated, res1.resolved, res1.notified, res1.failed) == (
        1,
        0,
        0,
        1,
        0,
    )
    alert = db.alerts[1]
    assert alert.severity == "WARNING"
    assert alert.state == "OPEN"
    assert alert.context["notified_severity"] == "WARNING"

    # Tick 2: ACK por API + escalada a CRITICAL (900 s fuera de rango) -> vuelve a OPEN
    t2 = T0 + timedelta(minutes=10)
    db.ack(alert.alert_id, t2 - timedelta(minutes=1))
    db.facts = [_make_facts(t2, temp_c=12.0, oor_since=T0 - timedelta(seconds=310))]
    res2 = engine.tick(t2)
    assert (res2.opened, res2.escalated, res2.resolved, res2.notified) == (0, 1, 0, 1)
    assert alert.severity == "CRITICAL"
    assert alert.state == "OPEN"
    assert alert.acked_at is None
    assert alert.context["notified_severity"] == "CRITICAL"

    # Tick 3: ACK en CRITICAL -> no envía recordatorio tras 30 min
    t3 = t2 + timedelta(minutes=30)
    db.ack(alert.alert_id, t2 + timedelta(minutes=1))
    db.facts = [_make_facts(t3, temp_c=12.5, oor_since=T0 - timedelta(seconds=310))]
    res3 = engine.tick(t3)
    assert res3.notified == 0

    # Tick 4: 3 lecturas en rango -> resuelve y avisa una sola vez
    t4 = t3 + timedelta(minutes=3)
    db.facts = [_make_facts(t4, temp_c=5.0, oor_since=None, in_range_n=3)]
    res4 = engine.tick(t4)
    assert (res4.resolved, res4.notified) == (1, 1)
    assert alert.state == "RESOLVED"
    assert alert.resolved_at == t4
    assert alert.context["resolved_notified"] is True

    # Tick 5 sin cambios: no genera logs ni avisos repetidos
    before_logs = len(_parse_logs(buf))
    res5 = engine.tick(t4 + timedelta(seconds=15))
    assert res5 == engine.tick(t4 + timedelta(seconds=30))
    assert (res5.opened, res5.escalated, res5.resolved, res5.notified) == (0, 0, 0, 0)
    assert len(_parse_logs(buf)) == before_logs


def test_engine_probable_cause_window_5min_vs_11min(cfg: RulesConfig):
    """R01 incluye probable_cause si R02 abrió hace 5 min, pero no si abrió hace 11 min."""
    db = FakeDb()
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: T0)
    engine = Engine(db=db, notifier=LogNotifier(logger), cfg=cfg, logger=logger)

    # Dispositivo A: R02 abierta hace 5 min
    t_open_a = T0 - timedelta(minutes=5)
    db.alerts[100] = _StoredAlert(
        alert_id=100,
        device_id="SIM-HA-001",
        rule_id="R02",
        severity="INFO",
        state="OPEN",
        opened_at=t_open_a,
    )
    # Dispositivo B: R02 abierta hace 11 min
    t_open_b = T0 - timedelta(minutes=11)
    db.alerts[101] = _StoredAlert(
        alert_id=101,
        device_id="SIM-HA-002",
        rule_id="R02",
        severity="INFO",
        state="OPEN",
        opened_at=t_open_b,
    )
    db.next_id = 102

    db.facts = [
        _make_facts(
            T0,
            device_id="SIM-HA-001",
            temp_c=10.0,
            oor_since=T0 - timedelta(seconds=310),
        ),
        _make_facts(
            T0,
            device_id="SIM-HA-002",
            temp_c=10.0,
            oor_since=T0 - timedelta(seconds=310),
        ),
    ]
    res = engine.tick(T0)
    assert res.opened == 2

    by_dev = {a.device_id: a for a in db.alerts.values() if a.rule_id == "R01"}
    assert by_dev["SIM-HA-001"].context.get("probable_cause") == "door_open_or_load"
    assert "probable_cause" not in by_dev["SIM-HA-002"].context


def test_engine_stale_data_preserves_other_rules_and_lock_busy_skips_tick(cfg: RulesConfig):
    """Datos obsoletos mantienen alertas activas salvo R03; lock ocupado no lee ni escribe."""
    db = FakeDb()
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: T0)
    engine = Engine(db=db, notifier=LogNotifier(logger), cfg=cfg, logger=logger)

    # Alerta R04 activa previa; hechos con silence_s=181 y batería 100 % (no debe resolver R04)
    db.alerts[1] = _StoredAlert(
        alert_id=1,
        device_id="SIM-HA-001",
        rule_id="R04",
        severity="WARNING",
        state="OPEN",
        opened_at=T0 - timedelta(minutes=5),
        last_notified_at=T0 - timedelta(minutes=5),
        context={"notified_severity": "WARNING"},
    )
    db.next_id = 2
    db.facts = [_make_facts(T0, silence_s=181.0, battery_pct=100.0)]

    res = engine.tick(T0)
    assert (res.opened, res.resolved) == (1, 0)
    assert db.alerts[1].state == "OPEN"
    assert db.alerts[2].rule_id == "R03"

    # Candado ocupado: omite por completo lectura de hechos, escrituras y avisos
    db.lock_available = False
    writes_before = db.writes
    facts_calls_before = db.load_facts_calls
    res_busy = engine.tick(T0 + timedelta(seconds=15))

    assert res_busy.lock_busy is True
    assert (res_busy.opened, res_busy.escalated, res_busy.resolved, res_busy.notified) == (
        0,
        0,
        0,
        0,
    )
    assert db.writes == writes_before
    assert db.load_facts_calls == facts_calls_before
    assert _parse_logs(buf)[-1]["event"] == "lock_busy"


def test_engine_restart_continuity_produces_zero_duplicates(cfg: RulesConfig):
    """Reemplazar la instancia de Engine sobre el mismo FakeDb equivale a una instancia única."""

    def run_sequence(restart_midway: bool) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
        db = FakeDb()
        sent: list[tuple[Any, ...]] = []
        logger = JsonLogger(stream=io.StringIO(), clock=lambda: T0)

        class CaptureNotifier:
            def send(self, notification: Notification) -> None:
                sent.append((notification.alert_id, notification.kind, notification.severity))

        eng = Engine(db=db, notifier=CaptureNotifier(), cfg=cfg, logger=logger)
        steps = [
            (T0, _make_facts(T0, temp_c=10.0, oor_since=T0 - timedelta(seconds=300))),
            (
                T0 + timedelta(minutes=5),
                _make_facts(
                    T0 + timedelta(minutes=5), temp_c=11.0, oor_since=T0 - timedelta(seconds=300)
                ),
            ),
            (
                T0 + timedelta(minutes=11),
                _make_facts(
                    T0 + timedelta(minutes=11), temp_c=13.0, oor_since=T0 - timedelta(seconds=300)
                ),
            ),
            (
                T0 + timedelta(minutes=41),
                _make_facts(
                    T0 + timedelta(minutes=41), temp_c=13.0, oor_since=T0 - timedelta(seconds=300)
                ),
            ),
            (
                T0 + timedelta(minutes=45),
                _make_facts(T0 + timedelta(minutes=45), temp_c=5.0, oor_since=None, in_range_n=3),
            ),
        ]
        for idx, (ts, f) in enumerate(steps):
            if restart_midway and idx in (2, 4):
                eng = Engine(db=db, notifier=CaptureNotifier(), cfg=cfg, logger=logger)
            db.facts = [replace(f)]
            eng.tick(ts)

        snapshot = [
            (r.alert_id, r.device_id, r.rule_id, r.severity, r.state, r.resolved_at)
            for r in sorted(db.alerts.values(), key=lambda a: a.alert_id)
        ]
        return snapshot, sent

    single_alerts, single_sent = run_sequence(restart_midway=False)
    restarted_alerts, restarted_sent = run_sequence(restart_midway=True)

    assert restarted_alerts == single_alerts
    assert restarted_sent == single_sent


def test_engine_notifier_failure_backoff_60s_and_reminder_30min(cfg: RulesConfig):
    """Fallo de notificador conserva alerta, respeta backoff 60 s y recuerda cada 30 min."""
    db = FakeDb()
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: T0)
    should_fail = [True]
    sent_kinds: list[str] = []

    class FlakyNotifier:
        def send(self, notification: Notification) -> None:
            if should_fail[0]:
                raise NotifyError("telegram_http_503")
            sent_kinds.append(notification.kind)

    engine = Engine(db=db, notifier=FlakyNotifier(), cfg=cfg, logger=logger)
    db.facts = [_make_facts(T0, battery_pct=8.0)]

    # Tick 1 (0 s): abre R04 CRITICAL, envío falla
    res0 = engine.tick(T0)
    assert (res0.opened, res0.notified, res0.failed) == (1, 0, 1)
    assert 1 in db.alerts
    assert "notified_severity" not in db.alerts[1].context
    assert _parse_logs(buf)[-1]["event"] == "notification_failed"

    # Tick 2 (+30 s): en backoff (< 60 s), no llama a send
    should_fail[0] = False
    t_30 = T0 + timedelta(seconds=30)
    db.facts = [_make_facts(t_30, battery_pct=8.0)]
    res30 = engine.tick(t_30)
    assert (res30.notified, res30.failed) == (0, 0)
    assert sent_kinds == []

    # Tick 3 (+60 s): sale de backoff, envía opened una vez
    t_60 = T0 + timedelta(seconds=60)
    db.facts = [_make_facts(t_60, battery_pct=8.0)]
    res60 = engine.tick(t_60)
    assert (res60.notified, res60.failed) == (1, 0)
    assert sent_kinds == ["opened"]
    assert db.alerts[1].context["notified_severity"] == "CRITICAL"

    # Tick 4 (+60 s + 1799 s): aún no toca recordatorio
    t_before_rem = t_60 + timedelta(seconds=1799)
    db.facts = [_make_facts(t_before_rem, battery_pct=8.0)]
    assert engine.tick(t_before_rem).notified == 0

    # Tick 5 (+60 s + 1800 s): envía recordatorio a los 30 min exactos
    t_rem = t_60 + timedelta(seconds=1800)
    db.facts = [_make_facts(t_rem, battery_pct=8.0)]
    res_rem = engine.tick(t_rem)
    assert res_rem.notified == 1
    assert sent_kinds == ["opened", "reminder"]


def test_engine_logs_never_leak_telegram_token_or_raw_payload(cfg: RulesConfig):
    """Con TelegramNotifier fallando, ningún log del motor incluye el token ni payloads."""
    db = FakeDb()
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: T0)
    token = ":".join(("123456", "SECRET-TOKEN"))

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=request)

    client = httpx.Client(transport=httpx.MockTransport(failing_handler))
    notifier = TelegramNotifier(token=token, chat_id="-100987", timeout_s=5, client=client)
    engine = Engine(db=db, notifier=notifier, cfg=cfg, logger=logger)

    db.facts = [_make_facts(T0, battery_pct=5.0)]
    res = engine.tick(T0)

    assert (res.opened, res.failed) == (1, 1)
    raw_logs = buf.getvalue()
    assert token not in raw_logs
    assert "api.telegram.org" not in raw_logs
    assert "site_name" not in raw_logs
