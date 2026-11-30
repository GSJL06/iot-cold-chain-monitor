"""Selección de avisos pendientes, formateo de mensajes y notificadores."""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

import httpx

from alert_engine.config import RulesConfig, Settings
from alert_engine.logs import JsonLogger
from alert_engine.rules import SEVERITY_RANK

AlertState = Literal["OPEN", "ACKNOWLEDGED", "RESOLVED"]
NotificationKind = Literal["opened", "escalated", "reminder", "resolved"]

_KIND_LABELS: dict[str, str] = {
    "opened": "ABIERTA",
    "escalated": "ESCALADA",
    "reminder": "RECORDATORIO",
    "resolved": "RESUELTA",
}

_RULE_NAMES: dict[str, str] = {
    "R01": "TEMP_EXCURSION",
    "R02": "RAPID_CHANGE",
    "R03": "DEVICE_SILENT",
    "R04": "LOW_BATTERY",
    "R05": "POWER_ON_BACKUP",
    "R06": "WEAK_SIGNAL",
}


@dataclass(frozen=True)
class AlertView:
    """Vista de una fila de alerta devuelta por el almacén."""

    alert_id: int
    device_id: str
    rule_id: str
    severity: str
    state: AlertState
    opened_at: datetime
    acked_at: datetime | None
    resolved_at: datetime | None
    last_notified_at: datetime | None
    context: dict[str, Any]


@dataclass(frozen=True)
class Notification:
    """Aviso formateado listo para entregar por un canal."""

    alert_id: int
    kind: NotificationKind
    severity: str
    text: str


class NotifyError(Exception):
    """Error al entregar una notificación por el canal externo."""


class Notifier(Protocol):
    """Puerto de salida para enviar notificaciones."""

    def send(self, notification: Notification) -> None:
        """Envía el aviso o lanza NotifyError si falla la entrega."""


def pending_notifications(
    alerts: Sequence[AlertView],
    now: datetime,
    cfg: RulesConfig,
) -> list[tuple[AlertView, NotificationKind]]:
    """Determina qué alertas requieren aviso en el instante now según la sección 7.1."""
    ordered = sorted(alerts, key=lambda a: (a.opened_at, a.alert_id))
    pending: list[tuple[AlertView, NotificationKind]] = []

    for alert in ordered:
        if alert.rule_id not in cfg.notifiable_rules:
            continue

        notified_sev = alert.context.get("notified_severity")
        if alert.state == "RESOLVED":
            if (
                notified_sev
                and not alert.context.get("resolved_notified")
                and alert.resolved_at is not None
                and (now - alert.resolved_at).total_seconds() <= cfg.resolved_window_s
            ):
                pending.append((alert, "resolved"))
            continue

        if notified_sev is None:
            pending.append((alert, "opened"))
            continue

        if (
            alert.severity in SEVERITY_RANK
            and notified_sev in SEVERITY_RANK
            and SEVERITY_RANK[alert.severity] > SEVERITY_RANK[notified_sev]
        ):
            pending.append((alert, "escalated"))
            continue

        if (
            alert.state == "OPEN"
            and alert.severity == "CRITICAL"
            and alert.last_notified_at is not None
            and (now - alert.last_notified_at).total_seconds() >= cfg.reminder_every_s
        ):
            pending.append((alert, "reminder"))

    return pending


def _ctx_str(context: dict[str, Any], key: str) -> str:
    """Extrae un texto seguro desde context o 'n/d' si falta."""
    val = context.get(key)
    if val is None or val == "":
        return "n/d"
    return str(val)


def _ctx_float(context: dict[str, Any], key: str) -> float | None:
    """Extrae un flotante finito desde context o None si falta o no es numérico."""
    val = context.get(key)
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _fmt_temp(context: dict[str, Any], key: str) -> str:
    """Formatea temperatura o límite de rango con un decimal o 'n/d'."""
    num = _ctx_float(context, key)
    return "n/d" if num is None else f"{num:.1f}"


def _fmt_rounded_int(val: float | None) -> str:
    """Formatea un valor numérico redondeado al entero más cercano o 'n/d'."""
    return "n/d" if val is None else str(round(val))


def _fmt_battery(context: dict[str, Any]) -> str:
    """Formatea el porcentaje de batería conservando enteros limpios."""
    num = _ctx_float(context, "battery_pct")
    if num is None:
        return "n/d"
    if num.is_integer():
        return str(int(num))
    return f"{num:.1f}"


def _fmt_backup(context: dict[str, Any]) -> str:
    """Formatea el estado de alimentación de respaldo en español."""
    val = context.get("on_backup_power")
    if isinstance(val, bool):
        return "sí" if val else "no"
    return "n/d"


def _detail_clause(kind: str, alert: AlertView, now: datetime) -> str:
    """Construye la cláusula específica de la regla o resolución."""
    ctx = alert.context
    if kind == "resolved":
        if alert.resolved_at is None:
            minutes_txt = "n/d"
        else:
            minutes_txt = str(round((alert.resolved_at - alert.opened_at).total_seconds() / 60.0))
        return f"Resuelta tras {minutes_txt} min."

    if alert.rule_id == "R01":
        mins = _fmt_rounded_int(_ctx_float(ctx, "minutes_out_of_range"))
        base = f"Fuera de rango desde hace {mins} min."
    elif alert.rule_id == "R03":
        sil = _ctx_float(ctx, "silence_s")
        mins = "n/d" if sil is None else str(round(sil / 60.0))
        base = f"Sin datos desde hace {mins} min."
    elif alert.rule_id == "R04":
        base = f"Batería {_fmt_battery(ctx)} %."
    elif alert.rule_id == "R05":
        mins = _fmt_rounded_int(_ctx_float(ctx, "minutes_on_backup"))
        base = f"Con batería de respaldo desde hace {mins} min."
    elif alert.rule_id == "R02":
        base = "Variación rápida de temperatura detectada."
    elif alert.rule_id == "R06":
        avg5 = _fmt_temp(ctx, "rssi_avg5")
        base = f"Señal débil (media {avg5} dBm)."
    else:
        base = "Condición de alerta activa."

    if kind == "reminder":
        ack_mins = round((now - alert.opened_at).total_seconds() / 60.0)
        return f"{base} Sin ACK desde hace {ack_mins} min."
    return base


def format_message(kind: str, alert: AlertView, now: datetime) -> str:
    """Formatea un aviso en texto plano en español según la sección 7.3."""
    if kind not in _KIND_LABELS:
        raise ValueError(f"Unsupported notification kind: {kind}")

    ctx = alert.context
    kind_label = _KIND_LABELS[kind]
    rule_name = _RULE_NAMES.get(alert.rule_id, alert.rule_id)

    line1 = f"[{alert.severity}] {kind_label} · {alert.rule_id} {rule_name}"
    line2 = f"{_ctx_str(ctx, 'site_name')} · {_ctx_str(ctx, 'device_label')} ({alert.device_id})"

    temp = _fmt_temp(ctx, "temp_c")
    min_c = _fmt_temp(ctx, "min_c")
    max_c = _fmt_temp(ctx, "max_c")
    detail = _detail_clause(kind, alert, now)
    line3 = f"Temperatura {temp} °C (rango {min_c} a {max_c} °C). {detail}"

    rssi = _fmt_rounded_int(_ctx_float(ctx, "rssi_dbm"))
    battery = _fmt_battery(ctx)
    backup = _fmt_backup(ctx)
    last_seen = _ctx_str(ctx, "last_seen")
    line4 = (
        f"Señal {rssi} dBm · Batería {battery} % · Respaldo: {backup} · Último dato: {last_seen}"
    )

    lines = [line1, line2, line3, line4]
    if ctx.get("probable_cause") == "door_open_or_load":
        lines.append("Posible causa: puerta abierta o carga reciente.")
    return "\n".join(lines)


class LogNotifier:
    """Notificador por defecto que emite cada aviso como evento JSON en logs."""

    def __init__(self, logger: JsonLogger) -> None:
        """Asocia el logger estructurado donde se registran los avisos."""
        self._logger = logger

    def send(self, notification: Notification) -> None:
        """Registra el evento notification_sent con los datos de la notificación."""
        self._logger.info(
            "notification_sent",
            alert_id=notification.alert_id,
            kind=notification.kind,
            severity=notification.severity,
            text=notification.text,
        )


class TelegramNotifier:
    """Notificador HTTP hacia la API de bots de Telegram sin exponer credenciales."""

    def __init__(
        self,
        token: str,
        chat_id: str,
        timeout_s: float,
        client: httpx.Client | None = None,
    ) -> None:
        """Configura credenciales, destinatario, timeout y cliente HTTP opcional."""
        self._token = token
        self._chat_id = chat_id
        self._timeout_s = timeout_s
        self._client = client

    def __repr__(self) -> str:
        """Devuelve representación segura sin incluir el token del bot."""
        return f"TelegramNotifier(chat_id={self._chat_id!r}, timeout_s={self._timeout_s!r})"

    def send(self, notification: Notification) -> None:
        """Envía el mensaje en texto plano o lanza NotifyError sin filtrar URL ni cuerpo."""
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        payload = {
            "chat_id": self._chat_id,
            "text": notification.text,
            "disable_web_page_preview": True,
        }
        try:
            if self._client is not None:
                resp = self._client.post(url, json=payload, timeout=self._timeout_s)
            else:
                with httpx.Client(timeout=self._timeout_s) as client:
                    resp = client.post(url, json=payload)
        except Exception as exc:
            # Suprimimos __cause__ y __context__ porque httpx incluye la URL (y token) en el error.
            raise NotifyError(f"telegram_{type(exc).__name__}") from None

        if resp.status_code != 200:
            raise NotifyError(f"telegram_http_{resp.status_code}") from None

        try:
            body = resp.json()
        except Exception as exc:
            raise NotifyError(f"telegram_{type(exc).__name__}") from None

        if not isinstance(body, dict) or body.get("ok") is not True:
            raise NotifyError("telegram_http_200") from None


def build_notifier(settings: Settings, logger: JsonLogger) -> Notifier:
    """Construye el notificador activo según settings.notifier."""
    if settings.notifier == "log":
        return LogNotifier(logger)
    if settings.notifier == "telegram":
        return TelegramNotifier(
            token=settings.telegram_token,
            chat_id=settings.telegram_chat_id,
            timeout_s=settings.telegram_timeout_s,
        )
    raise ValueError(f"Unsupported notifier: {settings.notifier}")
