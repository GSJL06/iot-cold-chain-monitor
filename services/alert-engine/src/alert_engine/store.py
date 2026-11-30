"""Acceso SQL parametrizado y pool de conexiones PostgreSQL para alert-engine."""

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import psycopg
from psycopg import Connection
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from alert_engine.config import RulesConfig, Settings
from alert_engine.engine import Store
from alert_engine.notify import AlertView
from alert_engine.rules import Facts

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

_T = TypeVar("_T")
_ADVISORY_LOCK_KEY = 4242

_FACTS_SQL = Path(__file__).with_name("facts.sql").read_text(encoding="utf-8")

_SQL_LOAD_ACTIVE_ALERTS = """
SELECT alert_id, device_id, rule_id, severity::text AS severity, state::text AS state,
       opened_at, acked_at, resolved_at, last_notified_at, context
FROM alerts
WHERE state <> 'RESOLVED'
ORDER BY opened_at, alert_id
"""

_SQL_HAS_RECENT_ALERT = """
SELECT EXISTS (
    SELECT 1 FROM alerts
    WHERE device_id = %s AND rule_id = %s AND opened_at >= %s
)
"""

_SQL_OPEN_ALERT = """
INSERT INTO alerts (device_id, rule_id, severity, state, opened_at, context)
VALUES (%s, %s, %s::alert_severity, 'OPEN', %s, %s::jsonb)
ON CONFLICT (device_id, rule_id) WHERE state <> 'RESOLVED' DO NOTHING
RETURNING alert_id
"""

_SQL_ESCALATE_ALERT = """
UPDATE alerts
SET severity = %s::alert_severity, state = 'OPEN', acked_at = NULL,
    context = context || %s::jsonb
WHERE alert_id = %s AND state <> 'RESOLVED'
"""

_SQL_RESOLVE_ALERT = """
UPDATE alerts
SET state = 'RESOLVED', resolved_at = %s
WHERE alert_id = %s AND state <> 'RESOLVED'
"""

_SQL_LOAD_NOTIFICATION_CANDIDATES = """
SELECT alert_id, device_id, rule_id, severity::text AS severity, state::text AS state,
       opened_at, acked_at, resolved_at, last_notified_at, context
FROM alerts
WHERE state <> 'RESOLVED'
   OR (state = 'RESOLVED' AND resolved_at >= %s)
ORDER BY opened_at, alert_id
"""

_SQL_MARK_NOTIFIED = """
UPDATE alerts
SET last_notified_at = %s,
    context = context || %s::jsonb
WHERE alert_id = %s
"""

_SQL_TRY_LOCK = "SELECT pg_try_advisory_xact_lock(%s)"


def build_conninfo(settings: Settings) -> str:
    """Construye el conninfo para el rol alert_engine sin registrar secretos."""
    return make_conninfo(
        host=settings.db_host,
        port=settings.db_port,
        dbname=settings.db_name,
        user="alert_engine",
        password=settings.db_password,
    )


def _row_to_alert_view(row: Mapping[str, Any]) -> AlertView:
    """Convierte una fila dict_row de alerts en AlertView."""
    raw_ctx = row["context"]
    return AlertView(
        alert_id=int(row["alert_id"]),
        device_id=str(row["device_id"]),
        rule_id=str(row["rule_id"]),
        severity=str(row["severity"]),
        state=row["state"],
        opened_at=row["opened_at"],
        acked_at=row["acked_at"],
        resolved_at=row["resolved_at"],
        last_notified_at=row["last_notified_at"],
        context=dict(raw_ctx) if raw_ctx is not None else {},
    )


def load_facts(conn: Connection[Any], now: datetime, cfg: RulesConfig) -> list[Facts]:
    """Ejecuta facts.sql con parámetros con nombre y devuelve la lista de Facts."""
    params = {
        "now": now,
        "lookback_s": float(cfg.lookback_s),
        "max_future_s": float(cfg.max_future_s),
        "stale_s": float(cfg.stale_after_s),
        "cls": cfg.class_names,
        "rate": cfg.class_rate_values,
    }
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_FACTS_SQL, params)
        return [Facts.from_row(row) for row in cur.fetchall()]


def load_active_alerts(conn: Connection[Any]) -> list[AlertView]:
    """Carga todas las alertas activas (estado OPEN o ACKNOWLEDGED)."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_SQL_LOAD_ACTIVE_ALERTS)
        return [_row_to_alert_view(row) for row in cur.fetchall()]


def has_recent_alert(
    conn: Connection[Any],
    device_id: str,
    rule_id: str,
    since: datetime,
) -> bool:
    """Comprueba si existe una alerta abierta para device_id y rule_id desde since."""
    with conn.cursor() as cur:
        cur.execute(_SQL_HAS_RECENT_ALERT, (device_id, rule_id, since))
        row = cur.fetchone()
        return bool(row[0]) if row is not None else False


def open_alert(
    conn: Connection[Any],
    device_id: str,
    rule_id: str,
    severity: str,
    opened_at: datetime,
    context: dict[str, Any],
) -> int | None:
    """Abre una alerta de forma idempotente o devuelve None ante conflicto de unicidad."""
    with conn.cursor() as cur:
        cur.execute(_SQL_OPEN_ALERT, (device_id, rule_id, severity, opened_at, Jsonb(context)))
        row = cur.fetchone()
        return int(row[0]) if row is not None else None


def escalate_alert(
    conn: Connection[Any],
    alert_id: int,
    severity: str,
    context_patch: dict[str, Any],
) -> None:
    """Sube la severidad de una alerta activa, anula ACK y mezcla context_patch."""
    with conn.cursor() as cur:
        cur.execute(_SQL_ESCALATE_ALERT, (severity, Jsonb(context_patch), alert_id))


def resolve_alert(conn: Connection[Any], alert_id: int, resolved_at: datetime) -> None:
    """Marca una alerta activa como RESOLVED en resolved_at."""
    with conn.cursor() as cur:
        cur.execute(_SQL_RESOLVE_ALERT, (resolved_at, alert_id))


def load_notification_candidates(
    conn: Connection[Any],
    now: datetime,
    window_s: float,
) -> list[AlertView]:
    """Carga alertas activas y resueltas dentro de la ventana window_s respecto a now."""
    cutoff = now - timedelta(seconds=window_s)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_SQL_LOAD_NOTIFICATION_CANDIDATES, (cutoff,))
        return [_row_to_alert_view(row) for row in cur.fetchall()]


def mark_notified(
    conn: Connection[Any],
    alert_id: int,
    now: datetime,
    context_patch: dict[str, Any],
) -> None:
    """Anota last_notified_at y mezcla context_patch en alerts.context."""
    with conn.cursor() as cur:
        cur.execute(_SQL_MARK_NOTIFIED, (now, Jsonb(context_patch), alert_id))


def try_lock(conn: Connection[Any]) -> bool:
    """Intenta adquirir el candado consultivo transaccional de evaluación."""
    with conn.cursor() as cur:
        cur.execute(_SQL_TRY_LOCK, (_ADVISORY_LOCK_KEY,))
        row = cur.fetchone()
        return bool(row[0]) if row is not None else False


class PgStore:
    """Adaptador Store que delega sobre una conexión PostgreSQL sin confirmar."""

    def __init__(self, conn: Connection[Any], cfg: RulesConfig) -> None:
        """Asocia la conexión activa y la configuración de reglas para load_facts."""
        self._conn = conn
        self._cfg = cfg

    def try_lock(self) -> bool:
        """Intenta tomar el candado consultivo de evaluación."""
        return try_lock(self._conn)

    def load_facts(self, now: datetime) -> list[Facts]:
        """Carga los hechos por dispositivo en el instante now."""
        return load_facts(self._conn, now, self._cfg)

    def load_active_alerts(self) -> list[AlertView]:
        """Carga las alertas no resueltas."""
        return load_active_alerts(self._conn)

    def has_recent_alert(self, device_id: str, rule_id: str, since: datetime) -> bool:
        """Consulta si el dispositivo abrió rule_id desde since."""
        return has_recent_alert(self._conn, device_id, rule_id, since)

    def open_alert(
        self,
        device_id: str,
        rule_id: str,
        severity: str,
        opened_at: datetime,
        context: dict[str, Any],
    ) -> int | None:
        """Inserta una nueva alerta OPEN de forma idempotente."""
        return open_alert(self._conn, device_id, rule_id, severity, opened_at, context)

    def escalate_alert(
        self,
        alert_id: int,
        severity: str,
        context_patch: dict[str, Any],
    ) -> None:
        """Sube severidad y reactiva a OPEN si había ACK."""
        escalate_alert(self._conn, alert_id, severity, context_patch)

    def resolve_alert(self, alert_id: int, resolved_at: datetime) -> None:
        """Marca la alerta como RESOLVED."""
        resolve_alert(self._conn, alert_id, resolved_at)

    def load_notification_candidates(self, now: datetime, window_s: float) -> list[AlertView]:
        """Carga alertas activas y resueltas dentro de la ventana."""
        return load_notification_candidates(self._conn, now, window_s)

    def mark_notified(
        self,
        alert_id: int,
        now: datetime,
        context_patch: dict[str, Any],
    ) -> None:
        """Registra la marca temporal y el contexto del aviso enviado."""
        mark_notified(self._conn, alert_id, now, context_patch)


class PgDb:
    """Envoltorio transaccional sobre psycopg_pool.ConnectionPool."""

    def __init__(self, conninfo: str, cfg: RulesConfig, pool_size: int = 2) -> None:
        """Inicializa el pool de conexiones hacia PostgreSQL con import perezoso."""
        import psycopg_pool

        self._cfg = cfg
        self._pool: ConnectionPool[Connection[Any]] = psycopg_pool.ConnectionPool(
            conninfo=conninfo,
            min_size=1,
            max_size=max(1, pool_size),
            open=True,
        )

    def __repr__(self) -> str:
        """Devuelve una representación segura sin exponer credenciales del conninfo."""
        return f"PgDb(pool_size={self._pool.max_size})"

    def run(self, fn: Callable[[Store], _T]) -> _T:
        """Ejecuta fn dentro de una transacción con commit o rollback automático."""
        with self._pool.connection() as conn, conn.transaction():
            return fn(PgStore(conn, self._cfg))

    def ping(self) -> bool:
        """Comprueba conectividad básica ejecutando SELECT 1."""
        try:
            with self._pool.connection(timeout=5.0) as conn, conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            return True
        except psycopg.Error:
            return False

    def close(self) -> None:
        """Cierra ordenadamente el pool de conexiones."""
        self._pool.close()
