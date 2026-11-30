"""Consulta rápida de alertas activas y recientes en TimescaleDB (solo lectura)."""

import argparse
import sys
from datetime import UTC, datetime

import _common
import psycopg

_SQL_LIST_DEFAULT = """
SELECT alert_id, device_id, rule_id, severity::text, state::text,
       opened_at, resolved_at, context->>'notified_severity', now()
FROM alerts
WHERE state <> 'RESOLVED'
   OR resolved_at >= now() - make_interval(hours => %s)
ORDER BY opened_at DESC, alert_id DESC
"""

_SQL_LIST_ALL = """
SELECT alert_id, device_id, rule_id, severity::text, state::text,
       opened_at, resolved_at, context->>'notified_severity', now()
FROM alerts
WHERE opened_at >= now() - make_interval(hours => %s)
   OR resolved_at >= now() - make_interval(hours => %s)
ORDER BY opened_at DESC, alert_id DESC
"""


def _format_utc(dt: datetime) -> str:
    """Formatea un datetime en ISO-8601 UTC sin microsegundos."""
    dt_utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return dt_utc.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_duration(opened_at: datetime, end_at: datetime) -> str:
    """Formatea la duración en formato legible compacto."""
    total_s = max(0, int((end_at - opened_at).total_seconds()))
    hours, rem = divmod(total_s, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    if minutes > 0:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def main() -> int:
    """Lista las alertas activas o de la ventana indicada y devuelve 0 o 2 si falla."""
    parser = argparse.ArgumentParser(
        description="Lista alertas activas y recientes desde TimescaleDB (solo lectura)",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=24,
        help="Ventana temporal en horas para alertas resueltas o --all (por defecto 24)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Muestra todas las alertas dentro de la ventana --hours, incluidas las resueltas",
    )
    args = parser.parse_args()

    if args.hours < 1:
        sys.stderr.write("Error: --hours debe ser >= 1\n")
        return 2

    try:
        conn = _common.db_connect()
    except (psycopg.Error, RuntimeError, OSError, ValueError) as exc:
        sys.stderr.write(f"Error conectando a la base de datos: {type(exc).__name__}\n")
        return 2

    try:
        with conn, conn.cursor() as cur:
            if args.all:
                cur.execute(_SQL_LIST_ALL, (args.hours, args.hours))
            else:
                cur.execute(_SQL_LIST_DEFAULT, (args.hours,))
            rows = cur.fetchall()
    except psycopg.Error as exc:
        sys.stderr.write(f"Error consultando alerts: {type(exc).__name__}\n")
        return 2
    finally:
        conn.close()

    if not rows:
        print("(sin alertas)")
        return 0

    header = (
        f"{'ID':>6}  {'DEVICE':<12}  {'RULE':<4}  {'SEVERITY':<8}  "
        f"{'STATE':<12}  {'OPENED_AT':<20}  {'DURATION':<9}  {'NOTIFIED'}"
    )
    print(header)
    print("-" * len(header))

    for (
        alert_id,
        device_id,
        rule_id,
        severity,
        state,
        opened_at,
        resolved_at,
        notified,
        db_now,
    ) in rows:
        end_ts = resolved_at if resolved_at is not None else db_now
        opened_str = _format_utc(opened_at)
        duration_str = _format_duration(opened_at, end_ts)
        notified_str = str(notified) if notified else "-"
        print(
            f"{int(alert_id):>6}  {device_id:<12}  {rule_id:<4}  {severity:<8}  "
            f"{state:<12}  {opened_str:<20}  {duration_str:<9}  {notified_str}"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
