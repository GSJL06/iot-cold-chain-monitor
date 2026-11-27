"""Evaluación pura de reglas de alerta, umbrales, histéresis y severidades."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from alert_engine.config import RulesConfig

SEVERITY_RANK: dict[str, int] = {"INFO": 1, "WARNING": 2, "CRITICAL": 3}
RULE_IDS: tuple[str, ...] = ("R01", "R02", "R03", "R04", "R05", "R06")

Action = Literal["open", "escalate", "resolve"]


@dataclass(frozen=True)
class Facts:
    """Hechos agregados por dispositivo devueltos por facts.sql."""

    device_id: str
    site_id: str
    site_name: str
    label: str
    storage_class: str
    min_c: float
    max_c: float
    latest_ts: datetime
    latest_received_at: datetime
    temp_c: float
    battery_pct: float
    rssi_dbm: int
    on_backup_power: bool
    silence_s: float
    oor_since: datetime | None
    in_range_n: int
    rate_n: int
    since_gap_n: int
    backup_since: datetime | None
    no_backup_n: int
    rssi_avg5: float | None
    n5: int

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Facts":
        """Construye Facts desde una fila SQL convirtiendo Decimal a float y None a 0."""
        raw_rssi_avg5 = row.get("rssi_avg5")
        return cls(
            device_id=str(row["device_id"]),
            site_id=str(row["site_id"]),
            site_name=str(row["site_name"]),
            label=str(row["label"]),
            storage_class=str(row["storage_class"]),
            min_c=float(row["min_c"]),
            max_c=float(row["max_c"]),
            latest_ts=row["latest_ts"],
            latest_received_at=row["latest_received_at"],
            temp_c=float(row["temp_c"]),
            battery_pct=float(row["battery_pct"]),
            rssi_dbm=int(row["rssi_dbm"]),
            on_backup_power=bool(row["on_backup_power"]),
            silence_s=float(row["silence_s"]),
            oor_since=row.get("oor_since"),
            in_range_n=_counter_int(row.get("in_range_n")),
            rate_n=_counter_int(row.get("rate_n")),
            since_gap_n=_counter_int(row.get("since_gap_n")),
            backup_since=row.get("backup_since"),
            no_backup_n=_counter_int(row.get("no_backup_n")),
            rssi_avg5=None if raw_rssi_avg5 is None else float(raw_rssi_avg5),
            n5=_counter_int(row.get("n5")),
        )


@dataclass(frozen=True)
class Decision:
    """Decisión de transición del ciclo de vida de una alerta."""

    action: Action
    severity: str | None = None


def _counter_int(value: Any) -> int:
    """Normaliza un contador SQL opcional convirtiendo None en 0."""
    return 0 if value is None else int(value)


def _duration_severity(
    start_ts: datetime | None,
    latest_ts: datetime,
    warning_s: float,
    critical_s: float,
) -> str | None:
    """Calcula severidad por duración transcurrida con umbrales inclusivos (>=)."""
    if start_ts is None:
        return None
    elapsed_s = (latest_ts - start_ts).total_seconds()
    if elapsed_s >= critical_s:
        return "CRITICAL"
    if elapsed_s >= warning_s:
        return "WARNING"
    return None


def trigger_severity(rule_id: str, facts: Facts, cfg: RulesConfig) -> str | None:
    """Devuelve la severidad con la que se cumple la condición de la regla, o None."""
    if rule_id == "R01":
        return _duration_severity(
            facts.oor_since, facts.latest_ts, cfg.r01_warning_s, cfg.r01_critical_s
        )
    if rule_id == "R02":
        return "INFO" if facts.rate_n >= cfg.r02_min_fast else None
    if rule_id == "R03":
        if facts.silence_s > cfg.r03_critical_s:
            return "CRITICAL"
        if facts.silence_s > cfg.stale_after_s:
            return "WARNING"
        return None
    if rule_id == "R04":
        if facts.battery_pct < cfg.r04_critical_pct:
            return "CRITICAL"
        if facts.battery_pct < cfg.r04_warning_pct:
            return "WARNING"
        return None
    if rule_id == "R05":
        return _duration_severity(
            facts.backup_since, facts.latest_ts, cfg.r05_warning_s, cfg.r05_critical_s
        )
    if rule_id == "R06":
        if facts.n5 == 5 and facts.rssi_avg5 is not None and facts.rssi_avg5 < cfg.r06_open_dbm:
            return "INFO"
        return None
    raise ValueError(f"Unknown rule_id: {rule_id}")


def can_resolve(rule_id: str, facts: Facts, cfg: RulesConfig) -> bool:
    """Indica si se cumplen las condiciones de resolución e histéresis de la regla."""
    if rule_id == "R01":
        return facts.in_range_n >= cfg.r01_resolve_n
    if rule_id == "R02":
        return facts.rate_n == 0
    if rule_id == "R03":
        return facts.silence_s <= cfg.stale_after_s and facts.since_gap_n >= cfg.r03_resolve_n
    if rule_id == "R04":
        return facts.battery_pct >= cfg.r04_resolve_pct
    if rule_id == "R05":
        return facts.no_backup_n >= cfg.r05_resolve_n
    if rule_id == "R06":
        return (
            facts.n5 == 5 and facts.rssi_avg5 is not None and facts.rssi_avg5 > cfg.r06_resolve_dbm
        )
    raise ValueError(f"Unknown rule_id: {rule_id}")


def decide(
    rule_id: str,
    facts: Facts,
    active_severity: str | None,
    cfg: RulesConfig,
) -> Decision | None:
    """Decide la acción sobre una regla aplicando datos obsoletos y no degradación."""
    if rule_id not in RULE_IDS:
        raise ValueError(f"Unknown rule_id: {rule_id}")
    if rule_id != "R03" and facts.silence_s > cfg.stale_after_s:
        return None

    sev = trigger_severity(rule_id, facts, cfg)
    if active_severity is None:
        return Decision("open", sev) if sev is not None else None

    if active_severity not in SEVERITY_RANK:
        raise ValueError(f"Unknown active_severity: {active_severity}")

    if sev is not None and SEVERITY_RANK[sev] > SEVERITY_RANK[active_severity]:
        return Decision("escalate", sev)
    if sev is None and can_resolve(rule_id, facts, cfg):
        return Decision("resolve", None)
    return None


def evaluate_device(
    facts: Facts,
    active: Mapping[str, str],
    cfg: RulesConfig,
) -> list[tuple[str, Decision]]:
    """Evalúa todas las reglas R01..R06 en orden para un dispositivo."""
    decisions: list[tuple[str, Decision]] = []
    for rule_id in RULE_IDS:
        decision = decide(rule_id, facts, active.get(rule_id), cfg)
        if decision is not None:
            decisions.append((rule_id, decision))
    return decisions
