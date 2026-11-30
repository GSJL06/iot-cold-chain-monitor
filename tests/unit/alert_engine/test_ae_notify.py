"""Pruebas unitarias para selección de avisos, formato y notificadores."""

import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from alert_engine.config import RulesConfig, Settings, load_rules
from alert_engine.logs import JsonLogger
from alert_engine.notify import (
    AlertView,
    LogNotifier,
    Notification,
    NotifyError,
    TelegramNotifier,
    build_notifier,
    format_message,
    pending_notifications,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_RULES_PATH = REPO_ROOT / "config" / "storage_classes.yaml"
NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def cfg() -> RulesConfig:
    """Carga la configuración real de reglas para probar las notificaciones."""
    return load_rules(REAL_RULES_PATH)


def _make_alert(**overrides: Any) -> AlertView:
    """Fábrica de AlertView con valores base válidos y contexto completo."""
    ctx: dict[str, Any] = {
        "site_id": "hosp-a",
        "site_name": "Hospital A (sintético)",
        "device_label": "Nevera vacunas 2",
        "storage_class": "REFRIGERATED",
        "temp_c": 12.3,
        "min_c": 2.0,
        "max_c": 8.0,
        "rssi_dbm": -78,
        "battery_pct": 100.0,
        "on_backup_power": False,
        "last_seen": "2026-01-01T05:17:05Z",
        "minutes_out_of_range": 17.0,
    }
    if "context" in overrides:
        ctx = overrides.pop("context")
    defaults: dict[str, Any] = {
        "alert_id": 1,
        "device_id": "SIM-HA-002",
        "rule_id": "R01",
        "severity": "WARNING",
        "state": "OPEN",
        "opened_at": NOW - timedelta(minutes=20),
        "acked_at": None,
        "resolved_at": None,
        "last_notified_at": None,
        "context": ctx,
    }
    defaults.update(overrides)
    return AlertView(**defaults)


def test_pending_notifications_lifecycle_cases(cfg: RulesConfig):
    """Cubre opened, escalated, reminder (1800 s, ACK, CRITICAL), resolved y reglas excluidas."""
    opened_alert = _make_alert(alert_id=10, opened_at=NOW - timedelta(minutes=5))
    escalated_alert = _make_alert(
        alert_id=11,
        severity="CRITICAL",
        opened_at=NOW - timedelta(minutes=15),
        last_notified_at=NOW - timedelta(minutes=10),
        context={"notified_severity": "WARNING"},
    )
    reminder_due = _make_alert(
        alert_id=12,
        severity="CRITICAL",
        opened_at=NOW - timedelta(minutes=40),
        last_notified_at=NOW - timedelta(seconds=1800),
        context={"notified_severity": "CRITICAL"},
    )
    reminder_too_early = _make_alert(
        alert_id=13,
        severity="CRITICAL",
        opened_at=NOW - timedelta(minutes=35),
        last_notified_at=NOW - timedelta(seconds=1799),
        context={"notified_severity": "CRITICAL"},
    )
    reminder_acked = _make_alert(
        alert_id=14,
        severity="CRITICAL",
        state="ACKNOWLEDGED",
        opened_at=NOW - timedelta(minutes=50),
        acked_at=NOW - timedelta(minutes=35),
        last_notified_at=NOW - timedelta(seconds=2400),
        context={"notified_severity": "CRITICAL"},
    )
    reminder_warning = _make_alert(
        alert_id=15,
        severity="WARNING",
        opened_at=NOW - timedelta(minutes=50),
        last_notified_at=NOW - timedelta(seconds=2400),
        context={"notified_severity": "WARNING"},
    )
    resolved_due = _make_alert(
        alert_id=16,
        state="RESOLVED",
        opened_at=NOW - timedelta(minutes=30),
        resolved_at=NOW - timedelta(minutes=1),
        last_notified_at=NOW - timedelta(minutes=25),
        context={"notified_severity": "WARNING"},
    )
    resolved_never_notified = _make_alert(
        alert_id=17,
        state="RESOLVED",
        opened_at=NOW - timedelta(minutes=10),
        resolved_at=NOW - timedelta(minutes=1),
        context={},
    )
    resolved_expired = _make_alert(
        alert_id=18,
        state="RESOLVED",
        opened_at=NOW - timedelta(days=2),
        resolved_at=NOW - timedelta(seconds=86401),
        last_notified_at=NOW - timedelta(days=2),
        context={"notified_severity": "WARNING"},
    )
    resolved_already_sent = _make_alert(
        alert_id=19,
        state="RESOLVED",
        opened_at=NOW - timedelta(minutes=30),
        resolved_at=NOW - timedelta(minutes=5),
        last_notified_at=NOW - timedelta(minutes=5),
        context={"notified_severity": "WARNING", "resolved_notified": True},
    )
    non_notifiable_r02 = _make_alert(alert_id=20, rule_id="R02", severity="INFO")
    non_notifiable_r06 = _make_alert(alert_id=21, rule_id="R06", severity="INFO")

    # Orden intencionalmente desordenado para validar orden estable (opened_at, alert_id).
    alerts = [
        opened_alert,
        non_notifiable_r02,
        resolved_due,
        reminder_too_early,
        reminder_due,
        resolved_never_notified,
        reminder_acked,
        escalated_alert,
        reminder_warning,
        resolved_expired,
        resolved_already_sent,
        non_notifiable_r06,
    ]

    result = pending_notifications(alerts, NOW, cfg)

    assert [(a.alert_id, kind) for a, kind in result] == [
        (12, "reminder"),
        (16, "resolved"),
        (11, "escalated"),
        (10, "opened"),
    ]


def test_format_message_exact_r01_and_probable_cause():
    """R01 con probable_cause reproduce exactamente el formato de la sección 7.3."""
    alert = _make_alert(
        severity="CRITICAL",
        context={
            "site_name": "Hospital A (sintético)",
            "device_label": "Nevera vacunas 2",
            "temp_c": 12.34,
            "min_c": 2.0,
            "max_c": 8.0,
            "minutes_out_of_range": 16.6,
            "rssi_dbm": -78,
            "battery_pct": 100.0,
            "on_backup_power": False,
            "last_seen": "2026-01-01T05:17:05Z",
            "probable_cause": "door_open_or_load",
        },
    )

    msg = format_message("opened", alert, NOW)

    assert msg == (
        "[CRITICAL] ABIERTA · R01 TEMP_EXCURSION\n"
        "Hospital A (sintético) · Nevera vacunas 2 (SIM-HA-002)\n"
        "Temperatura 12.3 °C (rango 2.0 a 8.0 °C). Fuera de rango desde hace 17 min.\n"
        "Señal -78 dBm · Batería 100 % · Respaldo: no · Último dato: 2026-01-01T05:17:05Z\n"
        "Posible causa: puerta abierta o carga reciente."
    )


def test_format_message_all_kinds_and_rules():
    """Soporta ABIERTA, ESCALADA, RECORDATORIO, RESUELTA y todas las reglas R01..R06."""
    base_ctx = {
        "site_name": "Farmacia B (sintética)",
        "device_label": "Nevera insulinas",
        "temp_c": 5.4,
        "min_c": 2.0,
        "max_c": 8.0,
        "rssi_dbm": -75,
        "battery_pct": 40.0,
        "on_backup_power": True,
        "last_seen": "2026-01-01T11:59:00Z",
        "silence_s": 245.0,
        "minutes_on_backup": 60.2,
        "rssi_avg5": -103.5,
    }

    r03_escalated = format_message(
        "escalated",
        _make_alert(rule_id="R03", severity="CRITICAL", context=base_ctx),
        NOW,
    )
    assert "[CRITICAL] ESCALADA · R03 DEVICE_SILENT" in r03_escalated
    assert "Sin datos desde hace 4 min." in r03_escalated
    assert "Respaldo: sí" in r03_escalated
    assert "Posible causa" not in r03_escalated

    r05_reminder = format_message(
        "reminder",
        _make_alert(
            rule_id="R05",
            severity="CRITICAL",
            opened_at=NOW - timedelta(minutes=50),
            context=base_ctx,
        ),
        NOW,
    )
    assert "[CRITICAL] RECORDATORIO · R05 POWER_ON_BACKUP" in r05_reminder
    assert "Con batería de respaldo desde hace 60 min." in r05_reminder
    assert "Sin ACK desde hace 50 min." in r05_reminder

    r04_resolved = format_message(
        "resolved",
        _make_alert(
            rule_id="R04",
            severity="WARNING",
            state="RESOLVED",
            opened_at=NOW - timedelta(minutes=22),
            resolved_at=NOW,
            context=base_ctx,
        ),
        NOW,
    )
    assert "[WARNING] RESUELTA · R04 LOW_BATTERY" in r04_resolved
    assert "Resuelta tras 22 min." in r04_resolved

    r02_msg = format_message("opened", _make_alert(rule_id="R02", severity="INFO"), NOW)
    r06_msg = format_message(
        "opened", _make_alert(rule_id="R06", severity="INFO", context=base_ctx), NOW
    )
    assert "R02 RAPID_CHANGE" in r02_msg
    assert "R06 WEAK_SIGNAL" in r06_msg
    assert "-103.5 dBm" in r06_msg


def test_format_message_missing_context_uses_nd_without_raising():
    """Claves ausentes en context se sustituyen por 'n/d' sin lanzar excepciones."""
    empty_alert = _make_alert(context={})
    msg = format_message("opened", empty_alert, NOW)

    assert "n/d · n/d (SIM-HA-002)" in msg
    assert "Temperatura n/d °C (rango n/d a n/d °C). Fuera de rango desde hace n/d min." in msg
    assert "Señal n/d dBm · Batería n/d % · Respaldo: n/d · Último dato: n/d" in msg


def test_log_notifier_writes_notification_sent():
    """LogNotifier emite el evento JSON notification_sent con los campos requeridos."""
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: NOW)
    notifier = LogNotifier(logger)

    notifier.send(Notification(alert_id=7, kind="opened", severity="WARNING", text="Aviso prueba"))

    entry = json.loads(buf.getvalue().strip())
    assert entry == {
        "ts": "2026-01-01T12:00:00Z",
        "level": "INFO",
        "service": "alert-engine",
        "event": "notification_sent",
        "alert_id": 7,
        "kind": "opened",
        "severity": "WARNING",
        "text": "Aviso prueba",
    }


def test_telegram_notifier_success_with_mock_transport():
    """TelegramNotifier envía JSON en texto plano sin parse_mode y valida ok=true."""
    captured: list[tuple[str, dict[str, Any]]] = []
    token = ":".join(("123456", "SECRET-TOKEN"))

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 99}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(token=token, chat_id="-100987", timeout_s=5, client=client)

    notifier.send(Notification(alert_id=1, kind="opened", severity="WARNING", text="Hola _mundo_"))

    assert len(captured) == 1
    url, body = captured[0]
    assert url == f"https://api.telegram.org/bot{token}/sendMessage"
    assert body == {
        "chat_id": "-100987",
        "text": "Hola _mundo_",
        "disable_web_page_preview": True,
    }
    assert "parse_mode" not in body


@pytest.mark.parametrize(
    ("status_code", "json_body", "expected_error"),
    [
        (400, {"ok": False, "description": "Bad Request"}, "telegram_http_400"),
        (200, {"ok": False, "description": "bot blocked"}, "telegram_http_200"),
    ],
)
def test_telegram_notifier_http_and_ok_false_failures(
    status_code: int,
    json_body: dict[str, Any],
    expected_error: str,
):
    """Respuestas distintas de HTTP 200 con ok=true lanzan NotifyError sin filtrar cuerpo."""
    token = ":".join(("123456", "SECRET-TOKEN"))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=json_body)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(token=token, chat_id="-100987", timeout_s=5, client=client)

    with pytest.raises(NotifyError) as exc_info:
        notifier.send(Notification(alert_id=1, kind="opened", severity="WARNING", text="Prueba"))

    assert str(exc_info.value) == expected_error
    assert token not in str(exc_info.value)
    assert "description" not in str(exc_info.value)


def test_telegram_notifier_timeout_network_errors_and_secret_never_leaks():
    """Timeout y error de red nunca filtran el token en excepción, repr ni salida de logger."""
    token = ":".join(("123456", "SECRET-TOKEN"))
    notif = Notification(alert_id=3, kind="opened", severity="CRITICAL", text="Alerta")

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    def net_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    for handler, expected_prefix in (
        (timeout_handler, "telegram_ConnectTimeout"),
        (net_handler, "telegram_ConnectError"),
    ):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        notifier = TelegramNotifier(token=token, chat_id="-100987", timeout_s=5, client=client)

        assert token not in repr(notifier)

        buf = io.StringIO()
        logger = JsonLogger(stream=buf, clock=lambda: NOW)

        with pytest.raises(NotifyError) as exc_info:
            notifier.send(notif)

        exc = exc_info.value
        assert str(exc) == expected_prefix
        assert exc.__cause__ is None
        assert token not in str(exc)
        assert token not in repr(exc)
        assert "api.telegram.org" not in str(exc)

        logger.warning("notification_failed", alert_id=notif.alert_id, error=str(exc))
        assert token not in buf.getvalue()


def test_build_notifier_selects_channel():
    """build_notifier devuelve LogNotifier o TelegramNotifier según settings.notifier."""
    logger = JsonLogger(stream=io.StringIO(), clock=lambda: NOW)
    cred_db = "-".join(("db", "cred", "alpha"))
    token = ":".join(("123456", "SECRET-TOKEN"))

    log_settings = Settings(
        db_host="localhost",
        db_port=5432,
        db_name="coldchain",
        db_password=cred_db,
        tick_s=15,
        rules_file=REAL_RULES_PATH,
        notifier="log",
        telegram_token="",
        telegram_chat_id="",
        telegram_timeout_s=5,
        log_level="INFO",
        heartbeat_path=Path("/", "tmp", "alert-engine.alive"),
    )
    assert isinstance(build_notifier(log_settings, logger), LogNotifier)

    tg_settings = Settings(
        db_host="localhost",
        db_port=5432,
        db_name="coldchain",
        db_password=cred_db,
        tick_s=15,
        rules_file=REAL_RULES_PATH,
        notifier="telegram",
        telegram_token=token,
        telegram_chat_id="-100987",
        telegram_timeout_s=5,
        log_level="INFO",
        heartbeat_path=Path("/", "tmp", "alert-engine.alive"),
    )
    tg_notifier = build_notifier(tg_settings, logger)
    assert isinstance(tg_notifier, TelegramNotifier)
    assert token not in repr(tg_notifier)
