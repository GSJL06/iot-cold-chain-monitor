"""Prueba de integración de 24 h (5761 ticks) sobre TimescaleDB con reinicios simulados."""

import io
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alert_engine.config import RulesConfig
from alert_engine.engine import Engine
from alert_engine.evaluation import Alert, evaluate
from alert_engine.logs import JsonLogger
from alert_engine.notify import Notification

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
_START_TS = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
_FIRST_TICK = datetime(2026, 1, 1, 0, 0, 15, tzinfo=UTC)
_TOTAL_TICKS = 5761
_RESTART_EVERY_TICKS = 480  # 120 min * 60 s / 15 s
_BATCH_SIZE = 2000

_INSERT_READING_SQL = """
INSERT INTO readings (
    ts, device_id, received_at, seq, temp_c, humidity_pct, rssi_dbm, battery_pct, on_backup_power
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


class _CaptureNotifier:
    """Notificador en memoria que registra cada Notification enviada."""

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)


def _generate_scenario(tmp_path: Path) -> tuple[Path, Path]:
    """Ejecuta el simulador en un subproceso escribiendo únicamente en tmp_path."""
    out_jsonl = tmp_path / "v24.jsonl"
    out_truth = tmp_path / "v24_truth.json"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "services" / "simulator" / "src")
    env["SIM_OUT_JSONL"] = str(out_jsonl)
    env["SIM_OUT_TRUTH"] = str(out_truth)

    # Usamos -c con rutas vía env para cumplir ruff S603 sin literales dinámicos en argv.
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os, runpy, sys; "
                "sys.argv = ['simulator', 'generate', "
                "'--scenario', 'config/scenarios/validation_24h.yaml', "
                "'--start', '2026-01-01T00:00:00Z', "
                "'--out', os.environ['SIM_OUT_JSONL'], "
                "'--truth', os.environ['SIM_OUT_TRUTH']]; "
                "runpy.run_module('simulator', run_name='__main__')"
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        check=True,
    )
    return out_jsonl, out_truth


def test_scenario_24h_with_restarts(
    rollback_db: Any,
    rules_cfg: RulesConfig,
    tmp_path: Path,
):
    """Reproduce 24 h (5761 ticks) con reinicios cada 120 min y valida métricas."""
    started_wall = time.monotonic()
    out_jsonl, out_truth = _generate_scenario(tmp_path)

    truth = json.loads(out_truth.read_text(encoding="utf-8"))
    eval_readings: list[dict[str, Any]] = []
    db_rows: list[tuple[Any, ...]] = []

    with open(out_jsonl, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            item = json.loads(line)
            ts = datetime.fromisoformat(item["ts"])
            received_at = ts + timedelta(seconds=1)
            db_rows.append(
                (
                    ts,
                    item["device_id"],
                    received_at,
                    int(item["seq"]),
                    float(item["temp_c"]),
                    item.get("humidity_pct"),
                    int(item["rssi_dbm"]),
                    float(item["battery_pct"]),
                    bool(item["on_backup_power"]),
                )
            )
            eval_readings.append(
                {
                    "device_id": item["device_id"],
                    "ts": ts,
                    "received_at": received_at,
                    "temp_c": float(item["temp_c"]),
                    "battery_pct": float(item["battery_pct"]),
                    "on_backup_power": bool(item["on_backup_power"]),
                }
            )

    with rollback_db.conn.cursor() as cur:
        for offset in range(0, len(db_rows), _BATCH_SIZE):
            cur.executemany(_INSERT_READING_SQL, db_rows[offset : offset + _BATCH_SIZE])

        cur.execute("SELECT device_id, min_c::float8, max_c::float8 FROM devices")
        ranges = {str(dev): (float(mn), float(mx)) for dev, mn, mx in cur.fetchall()}

    notifier = _CaptureNotifier()
    logger = JsonLogger(stream=io.StringIO())
    engine = Engine(db=rollback_db, notifier=notifier, cfg=rules_cfg, logger=logger)
    restarts = 0

    for tick_idx in range(_TOTAL_TICKS):
        if tick_idx > 0 and tick_idx % _RESTART_EVERY_TICKS == 0:
            engine = Engine(db=rollback_db, notifier=notifier, cfg=rules_cfg, logger=logger)
            restarts += 1
        now = _FIRST_TICK + timedelta(seconds=15 * tick_idx)
        engine.tick(now)

    with rollback_db.conn.cursor() as cur:
        cur.execute(
            "SELECT device_id, rule_id, severity::text, state::text, opened_at, resolved_at "
            "FROM alerts ORDER BY opened_at, alert_id"
        )
        raw_alerts = cur.fetchall()

    eval_alerts = [
        Alert(
            device_id=str(dev),
            rule_id=str(rule),
            severity=str(sev),
            opened_at=opened_at,
            resolved_at=resolved_at,
        )
        for dev, rule, sev, _state, opened_at, resolved_at in raw_alerts
    ]

    report = evaluate(
        alerts=eval_alerts,
        truth=truth,
        readings=eval_readings,
        notifiable=rules_cfg.notifiable_rules,
        period_s=int(rules_cfg.period_s),
        stale_after_s=int(rules_cfg.stale_after_s),
        cfg=rules_cfg,
        ranges=ranges,
    )

    elapsed_s = time.monotonic() - started_wall
    print()
    print(report.summary())
    print(f"TICKS={_TOTAL_TICKS}")
    print(f"ALERTS_TOTAL={len(eval_alerts)}")
    print(f"NOTIFICATIONS={len(notifier.sent)}")
    print(f"RESTARTS={restarts}")
    print(f"ELAPSED_S={elapsed_s:.2f}")

    assert report.recall_total == 10
    assert report.recall_hits == 10
    assert report.precision_total > 0
    assert (report.precision_hits / report.precision_total) >= 0.90
    assert report.benign_r01 == 0
    assert report.max_latency_s <= 30.0

    # Ningún par (alert_id, kind) repetido salvo reminder.
    seen_non_reminder: set[tuple[int, str]] = set()
    for notif in notifier.sent:
        if notif.kind == "reminder":
            continue
        pair = (notif.alert_id, notif.kind)
        assert pair not in seen_non_reminder
        seen_non_reminder.add(pair)

    # Como mucho una alerta activa por (device_id, rule_id) y opened_at coherente (>= _START_TS).
    active_pairs: set[tuple[str, str]] = set()
    for dev, rule, _sev, state, opened_at, _resolved_at in raw_alerts:
        assert opened_at >= _START_TS
        if state != "RESOLVED":
            key = (str(dev), str(rule))
            assert key not in active_pairs
            active_pairs.add(key)
