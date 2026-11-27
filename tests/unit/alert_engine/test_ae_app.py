"""Pruebas unitarias para app.run_loop, app.main y health (Heartbeat/is_alive)."""

import io
import json
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alert_engine.app import main as app_main
from alert_engine.app import run_loop
from alert_engine.engine import TickResult
from alert_engine.health import Heartbeat, is_alive
from alert_engine.health import main as health_main
from alert_engine.logs import JsonLogger

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


class _StubEngine:
    """Motor falso configurable para probar cadencia, fallos y contadores de run_loop."""

    def __init__(
        self,
        outcomes: list[TickResult | Exception],
        on_tick: Any = None,
    ) -> None:
        self._outcomes = list(outcomes)
        self._on_tick = on_tick
        self.calls: list[datetime] = []

    def tick(self, now: datetime) -> TickResult:
        idx = len(self.calls)
        self.calls.append(now)
        if self._on_tick is not None:
            self._on_tick(idx)
        if idx < len(self._outcomes):
            outcome = self._outcomes[idx]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return TickResult()


def test_run_loop_cadence_15s_and_max_ticks(tmp_path: Path):
    """Respeta cadencia de 15 s descontando la duración del tick y para en max_ticks."""
    mono = [100.0]
    sleeps: list[float] = []
    hb_path = tmp_path / "ae.alive"
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: T0)
    hb = Heartbeat(path=hb_path, clock=lambda: mono[0])

    def tick_cost(idx: int) -> None:
        # Tick 0 tarda 2 s; Tick 1 tarda 18 s (espera mínima 0 s).
        mono[0] += 2.0 if idx == 0 else 18.0

    engine = _StubEngine(
        outcomes=[
            TickResult(opened=1, notified=1),
            TickResult(resolved=1, notified=1),
            TickResult(),
        ],
        on_tick=tick_cost,
    )

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        mono[0] += secs

    run_loop(
        engine=engine,  # type: ignore[arg-type]
        tick_s=15.0,
        clock=lambda: mono[0],
        sleep=fake_sleep,
        now=lambda: T0 + timedelta(seconds=mono[0] - 100.0),
        heartbeat=hb,
        logger=logger,
        stop_event=threading.Event(),
        max_ticks=3,
    )

    assert len(engine.calls) == 3
    assert sleeps == [13.0, 0.0]
    assert hb_path.exists()


def test_run_loop_failure_backoff_no_heartbeat_safe_log_and_recovery(tmp_path: Path):
    """Un fallo no detiene el bucle, no late, no filtra exc ni crece >30 s y resetea al volver."""
    mono = [0.0]
    sleeps: list[float] = []
    hb_path = tmp_path / "ae.alive"
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: T0)
    hb = Heartbeat(path=hb_path, clock=lambda: mono[0])
    cred_marker = "_".join(("TOP", "SECRET", "CRED"))
    secret_conn_text = f"postgresql://alert_engine:{cred_marker}@db:5432/coldchain"

    outcomes: list[TickResult | Exception] = [
        RuntimeError(secret_conn_text),
        RuntimeError(secret_conn_text),
        RuntimeError(secret_conn_text),
        RuntimeError(secret_conn_text),
        RuntimeError(secret_conn_text),
        RuntimeError(secret_conn_text),
        RuntimeError(secret_conn_text),
        TickResult(opened=2, notified=1),
        TickResult(),
    ]
    engine = _StubEngine(outcomes=outcomes)

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        mono[0] += secs

    run_loop(
        engine=engine,  # type: ignore[arg-type]
        tick_s=15.0,
        clock=lambda: mono[0],
        sleep=fake_sleep,
        now=lambda: T0,
        heartbeat=hb,
        logger=logger,
        stop_event=threading.Event(),
        max_ticks=9,
    )

    # Backoff: 1, 2, 4, 8, 16, 30, 30 s adicionales a 15 s; luego 0 s al recuperarse en el tick 8.
    assert sleeps == [16.0, 17.0, 19.0, 23.0, 31.0, 45.0, 45.0, 15.0]
    assert hb_path.exists()

    raw_logs = buf.getvalue()
    assert secret_conn_text not in raw_logs
    assert cred_marker not in raw_logs
    events = [json.loads(line) for line in raw_logs.splitlines()]
    failed_events = [e for e in events if e["event"] == "tick_failed"]
    assert len(failed_events) == 7
    assert all(e["error"] == "RuntimeError" for e in failed_events)


def test_run_loop_stop_event_and_stats_every_900s(tmp_path: Path):
    """stop_event detiene el bucle y stats se registra al cumplirse 900 s acumulados."""
    mono = [0.0]
    stop_event = threading.Event()
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: T0)
    hb = Heartbeat(path=tmp_path / "ae.alive", clock=lambda: mono[0])

    def tick_and_stop(idx: int) -> None:
        if idx == 1:
            mono[0] += 900.0
            stop_event.set()

    engine = _StubEngine(
        outcomes=[
            TickResult(opened=1, escalated=1, notified=2),
            TickResult(resolved=1, failed=1),
        ],
        on_tick=tick_and_stop,
    )

    run_loop(
        engine=engine,  # type: ignore[arg-type]
        tick_s=15.0,
        clock=lambda: mono[0],
        sleep=lambda s: mono.__setitem__(0, mono[0] + s),
        now=lambda: T0,
        heartbeat=hb,
        logger=logger,
        stop_event=stop_event,
    )

    assert len(engine.calls) == 2
    events = [json.loads(line) for line in buf.getvalue().splitlines()]
    stats = [e for e in events if e["event"] == "stats"]
    assert len(stats) == 1
    assert stats[0]["ticks"] == 2
    assert stats[0]["failures"] == 0
    assert stats[0]["opened"] == 1
    assert stats[0]["escalated"] == 1
    assert stats[0]["resolved"] == 1
    assert stats[0]["notified"] == 2
    assert stats[0]["failed"] == 1


def test_heartbeat_and_is_alive_thresholds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Heartbeat e is_alive consideran vivo <= 60 s y muerto en 61 s o ausente."""
    hb_path = tmp_path / "alert-engine.alive"
    now_ref = [1000.0]
    hb = Heartbeat(path=hb_path, clock=lambda: now_ref[0])

    assert is_alive(hb_path, max_age_s=60.0, clock=lambda: now_ref[0]) is False

    hb.beat()
    assert hb_path.exists()
    assert is_alive(hb_path, max_age_s=60.0, clock=lambda: 1060.0) is True
    assert is_alive(hb_path, max_age_s=60.0, clock=lambda: 1061.0) is False

    monkeypatch.setenv("HEARTBEAT_PATH", str(hb_path))
    assert health_main() == 1

    Heartbeat(path=hb_path).beat()
    assert health_main() == 0


def test_main_without_env_returns_exit_2_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """main() sin variables obligatorias devuelve 2, mensaje claro en stderr y sin traza."""
    monkeypatch.setattr(os, "environ", {})

    exit_code = app_main()
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "POSTGRES_DB" in captured.err
    assert "Traceback" not in captured.err
    assert captured.out == ""
