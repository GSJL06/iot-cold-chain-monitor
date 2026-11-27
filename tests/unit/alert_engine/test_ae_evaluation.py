"""Pruebas unitarias para el evaluador y oráculo independiente (evaluation.py)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alert_engine.config import RulesConfig, load_rules
from alert_engine.evaluation import Alert, evaluate

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_RULES_PATH = REPO_ROOT / "config" / "storage_classes.yaml"
T0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def cfg() -> RulesConfig:
    """Carga la configuración real de reglas para las pruebas del evaluador."""
    return load_rules(REAL_RULES_PATH)


def _reading(
    device_id: str,
    minute: int,
    *,
    temp_c: float = 5.0,
    battery_pct: float = 100.0,
    on_backup_power: bool = False,
) -> dict[str, Any]:
    """Construye una lectura cruda sintética con received_at = ts + 1 s."""
    ts = T0 + timedelta(minutes=minute)
    return {
        "device_id": device_id,
        "ts": ts,
        "received_at": ts + timedelta(seconds=1),
        "temp_c": temp_c,
        "battery_pct": battery_pct,
        "on_backup_power": on_backup_power,
    }


def test_evaluate_minimal_scenario_with_fp_benign_and_oracle_latency(cfg: RulesConfig):
    """Evalúa 2 real_fault, 1 benigno, 1 falso positivo y latencias calculadas por el oráculo."""
    truth = [
        {
            "scenario": "door_left_open",
            "device_id": "SIM-HA-001",
            "class": "real_fault",
            "start_ts": "2026-01-01T00:10:00Z",
            "end_ts": "2026-01-01T00:25:00Z",
            "window_end_ts": "2026-01-01T01:55:00Z",
            "expected_rules": ["R01"],
            "forbidden_rules": [],
            "allowed_rules": ["R02"],
        },
        {
            "scenario": "node_offline",
            "device_id": "SIM-HA-002",
            "class": "real_fault",
            "start_ts": "2026-01-01T00:30:00Z",
            "end_ts": "2026-01-01T00:45:00Z",
            "window_end_ts": "2026-01-01T00:55:00Z",
            "expected_rules": ["R03"],
            "forbidden_rules": ["R01"],
            "allowed_rules": [],
        },
        {
            "scenario": "door_open",
            "device_id": "SIM-HA-003",
            "class": "benign",
            "start_ts": "2026-01-01T01:00:00Z",
            "end_ts": "2026-01-01T01:02:00Z",
            "window_end_ts": "2026-01-01T01:12:00Z",
            "expected_rules": ["R02"],
            "forbidden_rules": ["R01"],
            "allowed_rules": [],
        },
    ]

    # SIM-HA-001: fuera de rango desde minuto 12; cumple >= 300 s en minuto 17 (received 00:17:01Z)
    readings = [
        _reading("SIM-HA-001", 11, temp_c=6.0),
        *[_reading("SIM-HA-001", m, temp_c=9.5) for m in range(12, 20)],
        # SIM-HA-002: última lectura antes del silencio en minuto 29 (received 00:29:01Z);
        # condición R03 = 00:29:01 + 180 s = 00:32:01Z
        _reading("SIM-HA-002", 29, temp_c=5.0),
        _reading("SIM-HA-002", 46, temp_c=5.0),
    ]

    alerts = [
        # R01 abierta a las 00:17:15Z -> latencia exacta = 14.0 s
        Alert("SIM-HA-001", "R01", "WARNING", T0 + timedelta(minutes=17, seconds=15)),
        # R03 abierta a las 00:32:10Z -> latencia exacta = 9.0 s
        Alert("SIM-HA-002", "R03", "WARNING", T0 + timedelta(minutes=32, seconds=10)),
        # Falso positivo notificable fuera de cualquier fallo del dispositivo
        Alert("SIM-HA-003", "R04", "WARNING", T0 + timedelta(minutes=50)),
        # R02 diagnóstica dentro del evento benigno (no penaliza precisión y suma a benign_r02)
        Alert("SIM-HA-003", "R02", "INFO", T0 + timedelta(minutes=62)),
    ]

    report = evaluate(
        alerts=alerts,
        truth=truth,
        readings=readings,
        notifiable=cfg.notifiable_rules,
        period_s=cfg.period_s,
        stale_after_s=cfg.stale_after_s,
        cfg=cfg,
        ranges={"SIM-HA-001": (2.0, 8.0), "SIM-HA-002": (2.0, 8.0), "SIM-HA-003": (2.0, 8.0)},
    )

    assert report.recall_hits == 2
    assert report.recall_total == 2
    assert report.precision_hits == 2
    assert report.precision_total == 3
    assert report.benign_r01 == 0
    assert report.benign_r02_hits == 1
    assert report.benign_total == 1
    assert report.latencies == [14.0, 9.0]
    assert report.max_latency_s == 14.0
    assert report.summary() == (
        "RECALL=2/2\nPRECISION=2/3\nMAX_LATENCY_S=14.0\nBENIGN_R01=0\nBENIGN_R02=1/1"
    )


def test_evaluate_oracle_r04_r05_and_benign_r01_detection(cfg: RulesConfig):
    """El oráculo calcula R04/R05 y el reporte contabiliza R01 prohibida en evento benigno."""
    truth = [
        {
            "scenario": "power_outage",
            "device_id": "SIM-FB-001",
            "class": "real_fault",
            "start_ts": "2026-01-01T00:10:00Z",
            "end_ts": "2026-01-01T01:30:00Z",
            "window_end_ts": "2026-01-01T03:30:00Z",
            "expected_rules": ["R05", "R04"],
            "forbidden_rules": [],
            "allowed_rules": ["R01"],
        },
        {
            "scenario": "door_open",
            "device_id": "SIM-LC-003",
            "class": "benign",
            "start_ts": "2026-01-01T02:00:00Z",
            "end_ts": "2026-01-01T02:02:00Z",
            "window_end_ts": "2026-01-01T02:12:00Z",
            "expected_rules": ["R02"],
            "forbidden_rules": ["R01"],
            "allowed_rules": [],
        },
    ]

    readings = [
        _reading("SIM-FB-001", 9, on_backup_power=False, battery_pct=100.0),
        # Racha de respaldo desde minuto 10 -> >= 600 s en minuto 20 (received 00:20:01Z)
        *[
            _reading("SIM-FB-001", m, on_backup_power=True, battery_pct=80.0 - (m - 10))
            for m in range(10, 70)
        ],
        # Batería < 20 % por primera vez en minuto 71 (80 - 61 = 19.0, received 01:11:01Z)
        _reading("SIM-FB-001", 71, on_backup_power=True, battery_pct=19.0),
    ]

    alerts = [
        # R05 a las 00:20:15Z -> latencia = 14.0 s
        Alert("SIM-FB-001", "R05", "WARNING", T0 + timedelta(minutes=20, seconds=15)),
        # R04 antes de received_at (01:11:00Z) -> max(0, ...) = 0.0 s
        Alert("SIM-FB-001", "R04", "WARNING", T0 + timedelta(minutes=71)),
        # R01 prohibida dentro de evento benigno
        Alert("SIM-LC-003", "R01", "WARNING", T0 + timedelta(minutes=123)),
    ]

    report = evaluate(
        alerts=alerts,
        truth=truth,
        readings=readings,
        notifiable=cfg.notifiable_rules,
        period_s=cfg.period_s,
        stale_after_s=cfg.stale_after_s,
        cfg=cfg,
        ranges={"SIM-FB-001": (2.0, 8.0), "SIM-LC-003": (-90.0, -60.0)},
    )

    assert report.recall_hits == 1
    assert report.recall_total == 1
    assert report.precision_hits == 2
    assert report.precision_total == 3
    assert report.benign_r01 == 1
    assert report.benign_r02_hits == 0
    assert report.latencies == [14.0, 0.0]
    assert report.max_latency_s == 14.0
