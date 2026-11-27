"""Pruebas de integración de facts.sql, privilegios de rol e idempotencia en BD."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alert_engine.config import RulesConfig
from alert_engine.rules import Facts
from alert_engine.store import open_alert, resolve_alert

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
SEED_SQL_PATH = REPO_ROOT / "infra" / "timescaledb" / "init" / "003_seed.sql"
NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

_INSERT_READING_SQL = """
INSERT INTO readings (
    ts, device_id, received_at, seq, temp_c, humidity_pct, rssi_dbm, battery_pct, on_backup_power
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def _seeded_devices_by_class() -> dict[str, list[str]]:
    """Extrae los dispositivos sembrados en 003_seed.sql agrupados por clase."""
    sql_text = SEED_SQL_PATH.read_text(encoding="utf-8")
    pattern = re.compile(r"\('(SIM-[A-Z0-9-]+)',\s*'[a-z-]+',\s*'[^']*',\s*'([A-Z_]+)',")
    grouped: dict[str, list[str]] = {}
    for dev_id, cls_name in pattern.findall(sql_text):
        grouped.setdefault(cls_name, []).append(dev_id)
    return grouped


def _insert_readings(
    conn: psycopg.Connection[Any],
    rows: list[tuple[Any, ...]],
) -> None:
    """Siembra lecturas de prueba como administrador en la transacción actual."""
    with conn.cursor() as cur:
        cur.executemany(_INSERT_READING_SQL, rows)


def _reading_row(
    device_id: str,
    ts: datetime,
    seq: int,
    *,
    temp_c: float = 5.0,
    humidity_pct: float | None = 50.0,
    rssi_dbm: int = -70,
    battery_pct: float = 100.0,
    on_backup_power: bool = False,
    received_at: datetime | None = None,
) -> tuple[Any, ...]:
    """Construye una tupla para insertar en readings (received_at = ts + 1 s por defecto)."""
    recv = ts + timedelta(seconds=1) if received_at is None else received_at
    return (
        ts,
        device_id,
        recv,
        seq,
        temp_c,
        humidity_pct,
        rssi_dbm,
        battery_pct,
        on_backup_power,
    )


def _fact_for(facts: list[Facts], device_id: str) -> Facts:
    """Localiza los hechos de device_id en el resultado de load_facts."""
    for item in facts:
        if item.device_id == device_id:
            return item
    raise AssertionError(f"Missing facts for {device_id}")


def test_facts_sql_oor_in_range_and_boundary_max_c(rollback_db: Any):
    """Verifica oor_since, in_range_n tras volver a rango y límite inclusivo max_c."""
    by_class = _seeded_devices_by_class()
    dev_ref = by_class["REFRIGERATED"][0]

    t_start = NOW - timedelta(minutes=10)
    rows = [
        _reading_row(dev_ref, t_start - timedelta(minutes=1), 1, temp_c=5.0),
        _reading_row(dev_ref, t_start, 2, temp_c=9.5),
        _reading_row(dev_ref, t_start + timedelta(minutes=2), 3, temp_c=10.0),
    ]
    _insert_readings(rollback_db.conn, rows)

    facts_oor = _fact_for(rollback_db.run(lambda s: s.load_facts(NOW)), dev_ref)
    assert facts_oor.oor_since == t_start
    assert facts_oor.in_range_n == 0

    # Vuelve exactamente a max_c (8.0 -> dentro de rango) durante 3 lecturas
    recovery = [
        _reading_row(dev_ref, t_start + timedelta(minutes=4), 4, temp_c=8.0),
        _reading_row(dev_ref, t_start + timedelta(minutes=5), 5, temp_c=6.5),
        _reading_row(dev_ref, t_start + timedelta(minutes=6), 6, temp_c=5.0),
    ]
    _insert_readings(rollback_db.conn, recovery)

    facts_ok = _fact_for(rollback_db.run(lambda s: s.load_facts(NOW)), dev_ref)
    assert facts_ok.oor_since is None
    assert facts_ok.in_range_n == 3


def test_facts_sql_rate_n_gap_and_since_gap_n(rollback_db: Any):
    """Verifica rate_n por clase, exclusión de pasos sobre huecos >180 s y since_gap_n."""
    by_class = _seeded_devices_by_class()
    dev_ref = by_class["REFRIGERATED"][0]
    dev_ultra = by_class["ULTRA_FROZEN"][0]

    # Salto brusco (>0.5 °C/min) en refrigerado y luego hueco de 240 s (> stale_after_s=180)
    t0 = NOW - timedelta(minutes=12)
    rows_ref = [
        _reading_row(dev_ref, t0, 1, temp_c=4.0),
        _reading_row(dev_ref, t0 + timedelta(minutes=1), 2, temp_c=5.0),
        _reading_row(dev_ref, t0 + timedelta(minutes=2), 3, temp_c=6.0),
        _reading_row(dev_ref, t0 + timedelta(minutes=3), 4, temp_c=7.0),
    ]
    _insert_readings(rollback_db.conn, rows_ref)
    f1 = _fact_for(rollback_db.run(lambda s: s.load_facts(NOW)), dev_ref)
    assert f1.rate_n == 3

    # Hueco de 240 s con gran salto de temperatura (NO cuenta como paso rápido) + 1 lectura estable
    rows_gap = [
        _reading_row(dev_ref, t0 + timedelta(minutes=7), 5, temp_c=2.0),
        _reading_row(dev_ref, t0 + timedelta(minutes=8), 6, temp_c=2.1),
    ]
    _insert_readings(rollback_db.conn, rows_gap)
    f2 = _fact_for(rollback_db.run(lambda s: s.load_facts(NOW)), dev_ref)
    assert f2.rate_n == 0
    assert f2.since_gap_n == 2

    # ULTRA_FROZEN admite hasta 1.0 °C/min; 0.8 no dispara y 1.5 sí
    rows_ultra = [
        _reading_row(dev_ultra, t0, 1, temp_c=-80.0, humidity_pct=None),
        _reading_row(dev_ultra, t0 + timedelta(minutes=1), 2, temp_c=-79.2, humidity_pct=None),
        _reading_row(dev_ultra, t0 + timedelta(minutes=2), 3, temp_c=-77.7, humidity_pct=None),
    ]
    _insert_readings(rollback_db.conn, rows_ultra)
    f_ultra = _fact_for(rollback_db.run(lambda s: s.load_facts(NOW)), dev_ultra)
    assert f_ultra.rate_n == 1


def test_facts_sql_backup_rssi_silence_visibility_and_no_readings(rollback_db: Any):
    """Verifica backup_since, no_backup_n, rssi_avg5/n5, silence_s, visibilidad y sin lecturas."""
    by_class = _seeded_devices_by_class()
    dev_a = by_class["REFRIGERATED"][0]
    dev_b = by_class["REFRIGERATED"][1]
    dev_empty = by_class["ULTRA_FROZEN"][0]

    # dev_a: 4 lecturas -> n5=4; racha respaldo y luego 2 lecturas sin respaldo
    t0 = NOW - timedelta(minutes=15)
    rows_a = [
        _reading_row(dev_a, t0, 1, rssi_dbm=-100, on_backup_power=True),
        _reading_row(dev_a, t0 + timedelta(minutes=1), 2, rssi_dbm=-102, on_backup_power=True),
        _reading_row(dev_a, t0 + timedelta(minutes=2), 3, rssi_dbm=-104, on_backup_power=True),
        _reading_row(dev_a, t0 + timedelta(minutes=3), 4, rssi_dbm=-106, on_backup_power=True),
    ]
    _insert_readings(rollback_db.conn, rows_a)
    fa = _fact_for(rollback_db.run(lambda s: s.load_facts(NOW)), dev_a)
    assert fa.backup_since == t0
    assert fa.no_backup_n == 0
    assert fa.n5 == 4
    assert fa.rssi_avg5 == pytest.approx(-103.0)

    _insert_readings(
        rollback_db.conn,
        [
            _reading_row(dev_a, t0 + timedelta(minutes=4), 5, rssi_dbm=-78, on_backup_power=False),
            _reading_row(dev_a, t0 + timedelta(minutes=5), 6, rssi_dbm=-70, on_backup_power=False),
        ],
    )
    fa2 = _fact_for(rollback_db.run(lambda s: s.load_facts(NOW)), dev_a)
    assert fa2.backup_since is None
    assert fa2.no_backup_n == 2
    assert fa2.n5 == 5
    # Media de las últimas 5: (-102 - 104 - 106 - 78 - 70) / 5 = -92.0
    assert fa2.rssi_avg5 == pytest.approx(-92.0)

    # dev_b: silence_s usa received_at; ts futuro +300 visible, +301 y received_at > now invisibles
    _insert_readings(
        rollback_db.conn,
        [
            _reading_row(
                dev_b,
                NOW - timedelta(seconds=10),
                1,
                received_at=NOW - timedelta(seconds=400),
            ),
            # Lectura futura aún no recibida (received_at > NOW) -> invisible
            _reading_row(
                dev_b,
                NOW - timedelta(seconds=5),
                2,
                received_at=NOW + timedelta(seconds=5),
            ),
        ],
    )
    fb = _fact_for(rollback_db.run(lambda s: s.load_facts(NOW)), dev_b)
    assert fb.silence_s == pytest.approx(400.0, abs=0.5)
    assert fb.latest_ts == NOW - timedelta(seconds=10)

    # ts = NOW + 300 s con received_at = NOW visible; +301 s invisible
    _insert_readings(
        rollback_db.conn,
        [
            _reading_row(dev_b, NOW + timedelta(seconds=300), 3, received_at=NOW),
            _reading_row(dev_b, NOW + timedelta(seconds=301), 4, received_at=NOW),
        ],
    )
    fb_future = _fact_for(rollback_db.run(lambda s: s.load_facts(NOW)), dev_b)
    assert fb_future.latest_ts == NOW + timedelta(seconds=300)

    # Dispositivo sin lecturas no aparece en load_facts
    all_ids = {item.device_id for item in rollback_db.run(lambda s: s.load_facts(NOW))}
    assert dev_empty not in all_ids


def test_alert_engine_role_privileges(rollback_db: Any):
    """SET ROLE alert_engine: INSERT en readings y DELETE en alerts lanzan InsufficientPrivilege."""
    conn = rollback_db.conn
    by_class = _seeded_devices_by_class()
    dev_ref = by_class["REFRIGERATED"][0]

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET ROLE alert_engine")
                    cur.execute(
                        _INSERT_READING_SQL,
                        _reading_row(dev_ref, NOW, 1),
                    )
        finally:
            with conn.cursor() as cur:
                cur.execute("RESET ROLE")

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET ROLE alert_engine")
                    cur.execute("DELETE FROM alerts")
        finally:
            with conn.cursor() as cur:
                cur.execute("RESET ROLE")


def test_open_alert_is_idempotent(rollback_db: Any, rules_cfg: RulesConfig):
    """Dos open_alert activos devuelven id y None; tras resolver se puede abrir otra."""
    _ = rules_cfg
    by_class = _seeded_devices_by_class()
    dev_ref = by_class["REFRIGERATED"][0]

    first_id = rollback_db.run(
        lambda _s: open_alert(rollback_db.conn, dev_ref, "R01", "WARNING", NOW, {"temp_c": 10.0})
    )
    second_id = rollback_db.run(
        lambda _s: open_alert(rollback_db.conn, dev_ref, "R01", "WARNING", NOW, {"temp_c": 10.5})
    )
    assert isinstance(first_id, int)
    assert second_id is None

    rollback_db.run(
        lambda _s: resolve_alert(rollback_db.conn, first_id, NOW + timedelta(minutes=5))
    )

    third_id = rollback_db.run(
        lambda _s: open_alert(
            rollback_db.conn,
            dev_ref,
            "R01",
            "WARNING",
            NOW + timedelta(minutes=10),
            {"temp_c": 11.0},
        )
    )
    assert isinstance(third_id, int)
    assert third_id != first_id
