"""Bucle principal, señales de parada y composición del servicio alert-engine."""

import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from alert_engine import __version__
from alert_engine.config import ConfigError, RulesConfig, load_rules, load_settings
from alert_engine.engine import Engine
from alert_engine.health import Heartbeat
from alert_engine.logs import JsonLogger, get_logger, set_level
from alert_engine.notify import build_notifier
from alert_engine.store import PgDb, build_conninfo

_STATS_INTERVAL_S = 900.0
_MAX_FAILURE_BACKOFF_S = 30.0


def _rules_summary(cfg: RulesConfig) -> dict[str, Any]:
    """Serializa los parámetros de reglas para el evento de arranque sin secretos."""
    return asdict(cfg)


def run_loop(
    engine: Engine,
    tick_s: float,
    clock: Callable[[], float],
    sleep: Callable[[float], Any],
    now: Callable[[], datetime],
    heartbeat: Heartbeat,
    logger: JsonLogger,
    stop_event: threading.Event,
    max_ticks: int | None = None,
) -> None:
    """Ejecuta el bucle periódico de evaluación con backoff ante fallos y métricas."""
    ticks = 0
    failures = 0
    consecutive_failures = 0
    opened = 0
    escalated = 0
    resolved = 0
    notified = 0
    failed = 0
    last_stats_at = clock()

    while not stop_event.is_set() and (max_ticks is None or ticks < max_ticks):
        t0 = clock()
        try:
            result = engine.tick(now())
        except Exception as exc:
            ticks += 1
            failures += 1
            consecutive_failures += 1
            # Solo registramos el nombre de la clase para no filtrar datos de conexión.
            logger.error("tick_failed", error=type(exc).__name__)
        else:
            ticks += 1
            consecutive_failures = 0
            opened += result.opened
            escalated += result.escalated
            resolved += result.resolved
            notified += result.notified
            failed += result.failed
            heartbeat.beat()

        elapsed_stats = clock() - last_stats_at
        if elapsed_stats >= _STATS_INTERVAL_S:
            logger.info(
                "stats",
                ticks=ticks,
                failures=failures,
                opened=opened,
                escalated=escalated,
                resolved=resolved,
                notified=notified,
                failed=failed,
            )
            last_stats_at = clock()

        if stop_event.is_set() or (max_ticks is not None and ticks >= max_ticks):
            break

        base_wait = max(0.0, tick_s - (clock() - t0))
        backoff_s = (
            min(_MAX_FAILURE_BACKOFF_S, float(2 ** (consecutive_failures - 1)))
            if consecutive_failures > 0
            else 0.0
        )
        sleep(base_wait + backoff_s)


def main() -> int:
    """Inicializa configuración, dependencias, señales y ejecuta el motor de alertas."""
    try:
        settings = load_settings(os.environ)
        cfg = load_rules(settings.rules_file)
    except ConfigError as exc:
        sys.stderr.write(f"Configuration error: {exc}\n")
        return 2

    set_level(settings.log_level)
    logger = get_logger()

    db = PgDb(build_conninfo(settings), cfg)
    notifier = build_notifier(settings, logger)
    engine = Engine(db=db, notifier=notifier, cfg=cfg, logger=logger)
    heartbeat = Heartbeat(path=settings.heartbeat_path, clock=time.time)

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    logger.info(
        "started",
        version=__version__,
        tick_s=settings.tick_s,
        notifier=settings.notifier,
        rules=_rules_summary(cfg),
    )

    try:
        run_loop(
            engine=engine,
            tick_s=float(settings.tick_s),
            clock=time.monotonic,
            sleep=stop_event.wait,
            now=lambda: datetime.now(UTC),
            heartbeat=heartbeat,
            logger=logger,
            stop_event=stop_event,
        )
    finally:
        db.close()
        logger.info("stopped", version=__version__)

    return 0
