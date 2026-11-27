"""Pruebas unitarias para la evaluación pura de reglas en alert_engine.rules."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alert_engine.config import RulesConfig, load_rules
from alert_engine.rules import Decision, Facts, decide, evaluate_device

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_RULES_PATH = REPO_ROOT / "config" / "storage_classes.yaml"
FIXED_TS = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def cfg() -> RulesConfig:
    """Carga las reglas reales del proyecto para evaluar los casos del diseño."""
    return load_rules(REAL_RULES_PATH)


def make_facts(**overrides: Any) -> Facts:
    """Fábrica de hechos frescos y normales con sobreescritura por campo."""
    defaults: dict[str, Any] = {
        "device_id": "SIM-HA-001",
        "site_id": "hosp-a",
        "site_name": "Hospital A (sintético)",
        "label": "Nevera vacunas 1",
        "storage_class": "REFRIGERATED",
        "min_c": 2.0,
        "max_c": 8.0,
        "latest_ts": FIXED_TS,
        "latest_received_at": FIXED_TS - timedelta(seconds=10),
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


def _ts_ago(seconds: int) -> datetime:
    """Devuelve un instante relativo hacia atrás respecto a FIXED_TS."""
    return FIXED_TS - timedelta(seconds=seconds)


_DESIGN_5_1_CASES = [
    # R01 TEMP_EXCURSION (7 casos de la tabla 5.1)
    pytest.param(
        "R01",
        {"oor_since": _ts_ago(299), "temp_c": 10.0},
        None,
        None,
        id="R01_oor_299s_active_none_expects_none",
    ),
    pytest.param(
        "R01",
        {"oor_since": _ts_ago(300), "temp_c": 10.0},
        None,
        Decision("open", "WARNING"),
        id="R01_oor_300s_active_none_expects_open_WARNING",
    ),
    pytest.param(
        "R01",
        {"oor_since": _ts_ago(899), "temp_c": 10.0},
        "WARNING",
        None,
        id="R01_oor_899s_active_WARNING_expects_none",
    ),
    pytest.param(
        "R01",
        {"oor_since": _ts_ago(900), "temp_c": 10.0},
        "WARNING",
        Decision("escalate", "CRITICAL"),
        id="R01_oor_900s_active_WARNING_expects_escalate_CRITICAL",
    ),
    pytest.param(
        "R01",
        {"oor_since": None, "in_range_n": 2},
        "WARNING",
        None,
        id="R01_in_range_2_active_WARNING_expects_none",
    ),
    pytest.param(
        "R01",
        {"oor_since": None, "in_range_n": 3},
        "WARNING",
        Decision("resolve", None),
        id="R01_in_range_3_active_WARNING_expects_resolve",
    ),
    pytest.param(
        "R01",
        {"oor_since": _ts_ago(600), "temp_c": 10.0, "silence_s": 181.0},
        None,
        None,
        id="R01_oor_600s_silence_181s_active_none_expects_none_stale",
    ),
    # R02 RAPID_CHANGE (4 casos de la tabla 5.1)
    pytest.param(
        "R02",
        {"rate_n": 2},
        None,
        None,
        id="R02_rate_n_2_active_none_expects_none",
    ),
    pytest.param(
        "R02",
        {"rate_n": 3},
        None,
        Decision("open", "INFO"),
        id="R02_rate_n_3_active_none_expects_open_INFO",
    ),
    pytest.param(
        "R02",
        {"rate_n": 1},
        "INFO",
        None,
        id="R02_rate_n_1_active_INFO_expects_none",
    ),
    pytest.param(
        "R02",
        {"rate_n": 0},
        "INFO",
        Decision("resolve", None),
        id="R02_rate_n_0_active_INFO_expects_resolve",
    ),
    # R03 DEVICE_SILENT (8 casos de la tabla 5.1)
    pytest.param(
        "R03",
        {"silence_s": 180.0},
        None,
        None,
        id="R03_silence_180_0_active_none_expects_none",
    ),
    pytest.param(
        "R03",
        {"silence_s": 180.1},
        None,
        Decision("open", "WARNING"),
        id="R03_silence_180_1_active_none_expects_open_WARNING",
    ),
    pytest.param(
        "R03",
        {"silence_s": 600.0},
        None,
        Decision("open", "WARNING"),
        id="R03_silence_600_0_active_none_expects_open_WARNING",
    ),
    pytest.param(
        "R03",
        {"silence_s": 600.1},
        None,
        Decision("open", "CRITICAL"),
        id="R03_silence_600_1_active_none_expects_open_CRITICAL",
    ),
    pytest.param(
        "R03",
        {"silence_s": 700.0},
        "WARNING",
        Decision("escalate", "CRITICAL"),
        id="R03_silence_700_active_WARNING_expects_escalate_CRITICAL",
    ),
    pytest.param(
        "R03",
        {"silence_s": 200.0},
        "CRITICAL",
        None,
        id="R03_silence_200_active_CRITICAL_expects_none",
    ),
    pytest.param(
        "R03",
        {"silence_s": 10.0, "since_gap_n": 1},
        "CRITICAL",
        None,
        id="R03_fresh_since_gap_1_active_CRITICAL_expects_none",
    ),
    pytest.param(
        "R03",
        {"silence_s": 10.0, "since_gap_n": 2},
        "CRITICAL",
        Decision("resolve", None),
        id="R03_fresh_since_gap_2_active_CRITICAL_expects_resolve",
    ),
    # R04 LOW_BATTERY (8 casos de la tabla 5.1)
    pytest.param(
        "R04",
        {"battery_pct": 20.0},
        None,
        None,
        id="R04_battery_20_0_active_none_expects_none",
    ),
    pytest.param(
        "R04",
        {"battery_pct": 19.9},
        None,
        Decision("open", "WARNING"),
        id="R04_battery_19_9_active_none_expects_open_WARNING",
    ),
    pytest.param(
        "R04",
        {"battery_pct": 10.0},
        None,
        Decision("open", "WARNING"),
        id="R04_battery_10_0_active_none_expects_open_WARNING",
    ),
    pytest.param(
        "R04",
        {"battery_pct": 9.9},
        None,
        Decision("open", "CRITICAL"),
        id="R04_battery_9_9_active_none_expects_open_CRITICAL",
    ),
    pytest.param(
        "R04",
        {"battery_pct": 9.9},
        "WARNING",
        Decision("escalate", "CRITICAL"),
        id="R04_battery_9_9_active_WARNING_expects_escalate_CRITICAL",
    ),
    pytest.param(
        "R04",
        {"battery_pct": 25.0},
        "WARNING",
        None,
        id="R04_battery_25_active_WARNING_expects_none_hysteresis",
    ),
    pytest.param(
        "R04",
        {"battery_pct": 29.9},
        "WARNING",
        None,
        id="R04_battery_29_9_active_WARNING_expects_none",
    ),
    pytest.param(
        "R04",
        {"battery_pct": 30.0},
        "WARNING",
        Decision("resolve", None),
        id="R04_battery_30_0_active_WARNING_expects_resolve",
    ),
    # R05 POWER_ON_BACKUP (6 casos de la tabla 5.1)
    pytest.param(
        "R05",
        {"backup_since": _ts_ago(599), "on_backup_power": True},
        None,
        None,
        id="R05_backup_599s_active_none_expects_none",
    ),
    pytest.param(
        "R05",
        {"backup_since": _ts_ago(600), "on_backup_power": True},
        None,
        Decision("open", "WARNING"),
        id="R05_backup_600s_active_none_expects_open_WARNING",
    ),
    pytest.param(
        "R05",
        {"backup_since": _ts_ago(3599), "on_backup_power": True},
        "WARNING",
        None,
        id="R05_backup_3599s_active_WARNING_expects_none",
    ),
    pytest.param(
        "R05",
        {"backup_since": _ts_ago(3600), "on_backup_power": True},
        "WARNING",
        Decision("escalate", "CRITICAL"),
        id="R05_backup_3600s_active_WARNING_expects_escalate_CRITICAL",
    ),
    pytest.param(
        "R05",
        {"backup_since": None, "no_backup_n": 1},
        "WARNING",
        None,
        id="R05_no_backup_1_active_WARNING_expects_none",
    ),
    pytest.param(
        "R05",
        {"backup_since": None, "no_backup_n": 2},
        "WARNING",
        Decision("resolve", None),
        id="R05_no_backup_2_active_WARNING_expects_resolve",
    ),
    # R06 WEAK_SIGNAL (6 casos de la tabla 5.1)
    pytest.param(
        "R06",
        {"n5": 4, "rssi_avg5": -110.0},
        None,
        None,
        id="R06_n5_4_avg_minus110_active_none_expects_none",
    ),
    pytest.param(
        "R06",
        {"n5": 5, "rssi_avg5": -100.0},
        None,
        None,
        id="R06_n5_5_avg_minus100_0_active_none_expects_none",
    ),
    pytest.param(
        "R06",
        {"n5": 5, "rssi_avg5": -100.2},
        None,
        Decision("open", "INFO"),
        id="R06_n5_5_avg_minus100_2_active_none_expects_open_INFO",
    ),
    pytest.param(
        "R06",
        {"n5": 5, "rssi_avg5": -97.0},
        "INFO",
        None,
        id="R06_n5_5_avg_minus97_active_INFO_expects_none_hysteresis",
    ),
    pytest.param(
        "R06",
        {"n5": 5, "rssi_avg5": -95.0},
        "INFO",
        None,
        id="R06_n5_5_avg_minus95_0_active_INFO_expects_none",
    ),
    pytest.param(
        "R06",
        {"n5": 5, "rssi_avg5": -94.8},
        "INFO",
        Decision("resolve", None),
        id="R06_n5_5_avg_minus94_8_active_INFO_expects_resolve",
    ),
]


@pytest.mark.parametrize(
    ("rule_id", "overrides", "active_severity", "expected"),
    _DESIGN_5_1_CASES,
)
def test_decide_design_5_1_cases(
    cfg: RulesConfig,
    rule_id: str,
    overrides: dict[str, Any],
    active_severity: str | None,
    expected: Decision | None,
):
    """Verifica todos los casos de la tabla de decisión de la sección 5.1 del diseño."""
    facts = make_facts(**overrides)
    assert decide(rule_id, facts, active_severity, cfg) == expected


def test_evaluate_device_order_and_multiple_rules(cfg: RulesConfig):
    """evaluate_device evalúa y devuelve decisiones en orden estricto R01..R06."""
    facts = make_facts(
        oor_since=_ts_ago(360),
        temp_c=11.0,
        rate_n=3,
        silence_s=10.0,
        since_gap_n=2,
        battery_pct=9.5,
        no_backup_n=2,
        n5=5,
        rssi_avg5=-103.0,
    )
    active = {
        "R03": "WARNING",
        "R04": "WARNING",
        "R05": "WARNING",
    }

    decisions = evaluate_device(facts, active, cfg)

    assert decisions == [
        ("R01", Decision("open", "WARNING")),
        ("R02", Decision("open", "INFO")),
        ("R03", Decision("resolve", None)),
        ("R04", Decision("escalate", "CRITICAL")),
        ("R05", Decision("resolve", None)),
        ("R06", Decision("open", "INFO")),
    ]


def test_stale_data_only_allows_r03_decisions(cfg: RulesConfig):
    """Con datos obsoletos (silence_s=181), solo R03 puede producir decisiones."""
    facts = make_facts(
        silence_s=181.0,
        oor_since=_ts_ago(1200),
        temp_c=15.0,
        rate_n=5,
        battery_pct=5.0,
        backup_since=_ts_ago(4000),
        on_backup_power=True,
        n5=5,
        rssi_avg5=-115.0,
    )

    decisions = evaluate_device(facts, {}, cfg)
    assert decisions == [("R03", Decision("open", "WARNING"))]

    # Tampoco resuelve ni escala otras reglas activas mientras los datos estén obsoletos
    active = {"R01": "WARNING", "R02": "INFO", "R04": "WARNING", "R05": "WARNING", "R06": "INFO"}
    stale_resolve_facts = make_facts(
        silence_s=181.0,
        in_range_n=5,
        rate_n=0,
        battery_pct=90.0,
        no_backup_n=5,
        n5=5,
        rssi_avg5=-70.0,
    )
    assert evaluate_device(stale_resolve_facts, active, cfg) == [
        ("R03", Decision("open", "WARNING")),
    ]


def test_severity_never_downgrades(cfg: RulesConfig):
    """Una alerta CRITICAL activa no degrada a WARNING al bajar la severidad."""
    assert decide("R04", make_facts(battery_pct=15.0), "CRITICAL", cfg) is None
    assert decide("R01", make_facts(oor_since=_ts_ago(400)), "CRITICAL", cfg) is None
    assert decide("R05", make_facts(backup_since=_ts_ago(700)), "CRITICAL", cfg) is None


def test_facts_from_row_converts_none_counters_and_decimals():
    """Facts.from_row convierte contadores None en 0 y Decimal en float."""
    row = {
        "device_id": "SIM-HA-001",
        "site_id": "hosp-a",
        "site_name": "Hospital A (sintético)",
        "label": "Nevera vacunas 1",
        "storage_class": "REFRIGERATED",
        "min_c": Decimal("2.0"),
        "max_c": Decimal("8.0"),
        "latest_ts": FIXED_TS,
        "latest_received_at": FIXED_TS - timedelta(seconds=12),
        "temp_c": Decimal("5.5"),
        "battery_pct": Decimal("99.5"),
        "rssi_dbm": -72,
        "on_backup_power": False,
        "silence_s": Decimal("12.34"),
        "oor_since": None,
        "in_range_n": None,
        "rate_n": None,
        "since_gap_n": None,
        "backup_since": None,
        "no_backup_n": None,
        "rssi_avg5": Decimal("-72.4"),
        "n5": None,
    }

    facts = Facts.from_row(row)

    assert facts.min_c == 2.0
    assert isinstance(facts.min_c, float)
    assert facts.max_c == 8.0
    assert isinstance(facts.max_c, float)
    assert facts.temp_c == 5.5
    assert isinstance(facts.temp_c, float)
    assert facts.battery_pct == 99.5
    assert isinstance(facts.battery_pct, float)
    assert facts.silence_s == 12.34
    assert isinstance(facts.silence_s, float)
    assert facts.rssi_avg5 == -72.4
    assert isinstance(facts.rssi_avg5, float)
    assert facts.in_range_n == 0
    assert facts.rate_n == 0
    assert facts.since_gap_n == 0
    assert facts.no_backup_n == 0
    assert facts.n5 == 0
