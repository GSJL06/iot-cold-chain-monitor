"""Evaluador puro de recall, precisión, falsos positivos benignos y latencia."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from alert_engine.config import RulesConfig


@dataclass(frozen=True)
class Alert:
    """Alerta producida en una corrida para contrastar contra ground truth."""

    device_id: str
    rule_id: str
    severity: str
    opened_at: datetime
    resolved_at: datetime | None = None


@dataclass(frozen=True)
class Report:
    """Métricas de validación frente al escenario y lecturas crudas."""

    recall_hits: int
    recall_total: int
    precision_hits: int
    precision_total: int
    max_latency_s: float
    benign_r01: int
    benign_r02_hits: int
    benign_total: int
    latencies: list[float]

    def summary(self) -> str:
        """Devuelve un resumen multilínea legible de las métricas."""
        return "\n".join(
            [
                f"RECALL={self.recall_hits}/{self.recall_total}",
                f"PRECISION={self.precision_hits}/{self.precision_total}",
                f"MAX_LATENCY_S={self.max_latency_s:.1f}",
                f"BENIGN_R01={self.benign_r01}",
                f"BENIGN_R02={self.benign_r02_hits}/{self.benign_total}",
            ]
        )


def _parse_ts(value: datetime | str) -> datetime:
    """Normaliza un timestamp ISO o datetime a UTC con zona horaria."""
    if isinstance(value, str):
        dt = datetime.fromisoformat(value)
    else:
        dt = value
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _index_readings(
    readings: Sequence[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Agrupa y ordena lecturas crudas por device_id y ts creciente."""
    by_device: dict[str, list[dict[str, Any]]] = {}
    for row in readings:
        dev_id = str(row["device_id"])
        normalized = {
            "device_id": dev_id,
            "ts": _parse_ts(row["ts"]),
            "received_at": _parse_ts(row["received_at"]),
            "temp_c": float(row["temp_c"]),
            "battery_pct": float(row["battery_pct"]),
            "on_backup_power": bool(row["on_backup_power"]),
        }
        by_device.setdefault(dev_id, []).append(normalized)
    for dev_rows in by_device.values():
        dev_rows.sort(key=lambda r: r["ts"])
    return by_device


def _oracle_condition_time(
    rule_id: str,
    dev_readings: Sequence[dict[str, Any]],
    start_ts: datetime,
    win_end: datetime,
    stale_after_s: int,
    cfg: RulesConfig,
    dev_range: tuple[float, float] | None,
) -> datetime | None:
    """Calcula el instante en que la regla se cumple sobre las lecturas crudas."""
    if rule_id == "R01":
        if dev_range is None:
            raise ValueError("ranges must provide (min_c, max_c) for R01 latency evaluation")
        min_c, max_c = dev_range
        oor_start: datetime | None = None
        for row in dev_readings:
            if row["temp_c"] < min_c or row["temp_c"] > max_c:
                if oor_start is None:
                    oor_start = row["ts"]
                if (row["ts"] - oor_start).total_seconds() >= cfg.r01_warning_s:
                    cond_ts = row["received_at"]
                    if start_ts <= cond_ts <= win_end:
                        return cond_ts
            else:
                oor_start = None
        return None

    if rule_id == "R03":
        for idx, row in enumerate(dev_readings):
            cond_ts = row["received_at"] + timedelta(seconds=stale_after_s)
            if not (start_ts <= cond_ts <= win_end):
                continue
            if idx + 1 == len(dev_readings):
                return cond_ts
            gap_s = (dev_readings[idx + 1]["received_at"] - row["received_at"]).total_seconds()
            if gap_s > stale_after_s:
                return cond_ts
        return None

    if rule_id == "R04":
        for row in dev_readings:
            if (
                start_ts <= row["received_at"] <= win_end
                and row["battery_pct"] < cfg.r04_warning_pct
            ):
                return row["received_at"]
        return None

    if rule_id == "R05":
        backup_start: datetime | None = None
        for row in dev_readings:
            if row["on_backup_power"]:
                if backup_start is None:
                    backup_start = row["ts"]
                if (row["ts"] - backup_start).total_seconds() >= cfg.r05_warning_s:
                    cond_ts = row["received_at"]
                    if start_ts <= cond_ts <= win_end:
                        return cond_ts
            else:
                backup_start = None
        return None

    return None


def evaluate(
    alerts: Sequence[Alert],
    truth: list[dict[str, Any]],
    readings: Sequence[dict[str, Any]],
    notifiable: Sequence[str],
    period_s: int,
    stale_after_s: int,
    cfg: RulesConfig,
    ranges: Mapping[str, tuple[float, float]] | None = None,
) -> Report:
    """Evalúa recall, precisión, eventos benignos y latencia mediante oráculo independiente."""
    _ = period_s  # Mantenido en la firma para trazabilidad con la configuración de muestreo.
    notifiable_rules = tuple(notifiable)
    ranges_map = ranges or {}
    readings_by_device = _index_readings(readings)

    normalized_alerts = [
        Alert(
            device_id=a.device_id,
            rule_id=a.rule_id,
            severity=a.severity,
            opened_at=_parse_ts(a.opened_at),
            resolved_at=None if a.resolved_at is None else _parse_ts(a.resolved_at),
        )
        for a in alerts
    ]

    real_faults = [ev for ev in truth if ev.get("class") == "real_fault"]
    benign_events = [ev for ev in truth if ev.get("class") == "benign"]

    recall_hits = 0
    for ev in real_faults:
        dev_id = str(ev["device_id"])
        start_ts = _parse_ts(ev["start_ts"])
        win_end = _parse_ts(ev["window_end_ts"])
        expected = tuple(ev.get("expected_rules", ()))
        if any(
            a.device_id == dev_id and a.rule_id in expected and start_ts <= a.opened_at <= win_end
            for a in normalized_alerts
        ):
            recall_hits += 1

    notifiable_alerts = [a for a in normalized_alerts if a.rule_id in notifiable_rules]
    precision_hits = 0
    for alert in notifiable_alerts:
        matched = False
        for ev in real_faults:
            if ev.get("device_id") != alert.device_id:
                continue
            valid_rules = (*ev.get("expected_rules", ()), *ev.get("allowed_rules", ()))
            if alert.rule_id not in valid_rules:
                continue
            start_ts = _parse_ts(ev["start_ts"])
            win_end = _parse_ts(ev["window_end_ts"])
            if start_ts <= alert.opened_at <= win_end:
                matched = True
                break
        if matched:
            precision_hits += 1

    benign_r01 = 0
    for alert in normalized_alerts:
        if alert.rule_id != "R01":
            continue
        for ev in benign_events:
            if ev.get("device_id") != alert.device_id:
                continue
            forbidden = ev.get("forbidden_rules", ("R01",))
            if "R01" not in forbidden:
                continue
            start_ts = _parse_ts(ev["start_ts"])
            win_end = _parse_ts(ev["window_end_ts"])
            if start_ts <= alert.opened_at <= win_end:
                benign_r01 += 1
                break

    benign_r02_hits = 0
    for ev in benign_events:
        dev_id = str(ev["device_id"])
        start_ts = _parse_ts(ev["start_ts"])
        win_end = _parse_ts(ev["window_end_ts"])
        if any(
            a.device_id == dev_id and a.rule_id == "R02" and start_ts <= a.opened_at <= win_end
            for a in normalized_alerts
        ):
            benign_r02_hits += 1

    latencies: list[float] = []
    for ev in real_faults:
        dev_id = str(ev["device_id"])
        start_ts = _parse_ts(ev["start_ts"])
        win_end = _parse_ts(ev["window_end_ts"])
        dev_readings = readings_by_device.get(dev_id, ())
        for rule_id in ev.get("expected_rules", ()):
            if rule_id not in notifiable_rules:
                continue
            cond_ts = _oracle_condition_time(
                rule_id=str(rule_id),
                dev_readings=dev_readings,
                start_ts=start_ts,
                win_end=win_end,
                stale_after_s=stale_after_s,
                cfg=cfg,
                dev_range=ranges_map.get(dev_id),
            )
            if cond_ts is None:
                continue
            matching_alerts = sorted(
                (
                    a
                    for a in normalized_alerts
                    if a.device_id == dev_id
                    and a.rule_id == rule_id
                    and start_ts <= a.opened_at <= win_end
                ),
                key=lambda a: a.opened_at,
            )
            if not matching_alerts:
                continue
            latency_s = max(0.0, (matching_alerts[0].opened_at - cond_ts).total_seconds())
            latencies.append(latency_s)

    max_latency_s = max(latencies) if latencies else 0.0
    return Report(
        recall_hits=recall_hits,
        recall_total=len(real_faults),
        precision_hits=precision_hits,
        precision_total=len(notifiable_alerts),
        max_latency_s=max_latency_s,
        benign_r01=benign_r01,
        benign_r02_hits=benign_r02_hits,
        benign_total=len(benign_events),
        latencies=latencies,
    )
