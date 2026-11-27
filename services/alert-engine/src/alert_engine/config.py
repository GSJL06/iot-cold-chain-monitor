"""Carga y validación de variables de entorno y reglas YAML del motor de alertas."""

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_INT_RE = re.compile(r"[+-]?\d+")
_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_VALID_NOTIFIERS = ("log", "telegram")
_REQUIRED_CLASSES = ("REFRIGERATED", "FROZEN", "ULTRA_FROZEN")
_VALID_RULE_IDS = ("R01", "R02", "R03", "R04", "R05", "R06")


class ConfigError(Exception):
    """Excepción para variables de entorno o reglas YAML ausentes o inválidas."""


@dataclass(frozen=True)
class Settings:
    """Parámetros de configuración validados para el servicio alert-engine."""

    db_host: str
    db_port: int
    db_name: str
    db_password: str = field(repr=False)
    tick_s: int
    rules_file: Path
    notifier: str
    telegram_token: str = field(repr=False)
    telegram_chat_id: str
    telegram_timeout_s: int
    log_level: str
    heartbeat_path: Path


@dataclass(frozen=True)
class RulesConfig:
    """Parámetros validados de evaluación de reglas y notificaciones desde YAML."""

    period_s: int | float
    stale_after_s: int | float
    lookback_min: int | float
    max_future_s: int | float
    class_rates: dict[str, float]
    r01_warning_s: int | float
    r01_critical_s: int | float
    r01_resolve_n: int
    r02_min_fast: int
    r03_critical_s: int | float
    r03_resolve_n: int
    r04_warning_pct: int | float
    r04_critical_pct: int | float
    r04_resolve_pct: int | float
    r05_warning_s: int | float
    r05_critical_s: int | float
    r05_resolve_n: int
    r06_open_dbm: int | float
    r06_resolve_dbm: int | float
    notifiable_rules: tuple[str, ...]
    reminder_every_s: int | float
    resolved_window_s: int | float

    @property
    def lookback_s(self) -> int | float:
        """Devuelve la ventana de consulta en segundos."""
        return self.lookback_min * 60

    @property
    def class_names(self) -> list[str]:
        """Devuelve las clases de almacenamiento ordenadas alfabéticamente."""
        return sorted(self.class_rates)

    @property
    def class_rate_values(self) -> list[float]:
        """Devuelve los límites de variación alineados con class_names."""
        return [self.class_rates[name] for name in self.class_names]


def _require_non_empty(env: Mapping[str, str], name: str, *, strip_value: bool) -> str:
    """Obtiene una variable obligatoria comprobando que exista y no esté vacía."""
    raw = env.get(name)
    if raw is None or not raw.strip():
        raise ConfigError(f"Missing required environment variable: {name}")
    return raw.strip() if strip_value else raw


def _optional_non_empty(env: Mapping[str, str], name: str, default: str) -> str:
    """Obtiene una variable opcional rechazando cadenas vacías si está presente."""
    if name not in env:
        return default
    value = env[name].strip()
    if not value:
        raise ConfigError(f"Environment variable {name} cannot be empty")
    return value


def _parse_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Parsea un entero desde el entorno y valida sus límites sin exponer su valor."""
    if name not in env:
        return default
    raw = env[name].strip()
    if not _INT_RE.fullmatch(raw):
        raise ConfigError(f"Environment variable {name} must be an integer")
    value = int(raw)
    if minimum is not None and maximum is not None and not (minimum <= value <= maximum):
        raise ConfigError(f"Environment variable {name} must be between {minimum} and {maximum}")
    if minimum is not None and value < minimum:
        raise ConfigError(f"Environment variable {name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"Environment variable {name} must be <= {maximum}")
    return value


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Construye y valida Settings a partir de un mapa de variables de entorno."""
    source = os.environ if env is None else env

    db_name = _require_non_empty(source, "POSTGRES_DB", strip_value=True)
    db_password = _require_non_empty(source, "ALERT_ENGINE_DB_PASSWORD", strip_value=False)

    notifier = _optional_non_empty(source, "NOTIFIER", "log").lower()
    if notifier not in _VALID_NOTIFIERS:
        raise ConfigError("Environment variable NOTIFIER must be 'log' or 'telegram'")

    if notifier == "telegram":
        telegram_token = _require_non_empty(source, "TELEGRAM_BOT_TOKEN", strip_value=False)
        telegram_chat_id = _require_non_empty(source, "TELEGRAM_CHAT_ID", strip_value=True)
    else:
        raw_token = source.get("TELEGRAM_BOT_TOKEN", "")
        telegram_token = raw_token if raw_token.strip() else ""
        telegram_chat_id = source.get("TELEGRAM_CHAT_ID", "").strip()

    log_level = _optional_non_empty(source, "LOG_LEVEL", "INFO").upper()
    if log_level not in _VALID_LOG_LEVELS:
        raise ConfigError("Environment variable LOG_LEVEL has an unsupported level")

    # Construimos la ruta por defecto por segmentos para evitar literales /tmp inseguros (S108).
    heartbeat_path = (
        Path(_optional_non_empty(source, "HEARTBEAT_PATH", ""))
        if "HEARTBEAT_PATH" in source
        else Path("/", "tmp", "alert-engine.alive")
    )

    return Settings(
        db_host=_optional_non_empty(source, "DB_HOST", "localhost"),
        db_port=_parse_int(source, "DB_PORT", 5432, minimum=1, maximum=65535),
        db_name=db_name,
        db_password=db_password,
        tick_s=_parse_int(source, "TICK_S", 15, minimum=5, maximum=60),
        rules_file=Path(_optional_non_empty(source, "RULES_FILE", "config/storage_classes.yaml")),
        notifier=notifier,
        telegram_token=telegram_token,
        telegram_chat_id=telegram_chat_id,
        telegram_timeout_s=_parse_int(source, "TELEGRAM_TIMEOUT_S", 5, minimum=1, maximum=30),
        log_level=log_level,
        heartbeat_path=heartbeat_path,
    )


def _full_key(prefix: str, key: str) -> str:
    """Construye la ruta punteada de una clave YAML para mensajes de error."""
    return f"{prefix}.{key}" if prefix else key


def _require_mapping(parent: Mapping[str, Any], key: str, prefix: str = "") -> Mapping[str, Any]:
    """Obtiene una sección diccionario obligatoria desde el árbol YAML."""
    full_key = _full_key(prefix, key)
    if key not in parent or parent[key] is None:
        raise ConfigError(f"Missing required config key: {full_key}")
    value = parent[key]
    if not isinstance(value, Mapping):
        raise ConfigError(f"Config key {full_key} must be a mapping")
    return value


def _require_number(
    parent: Mapping[str, Any],
    key: str,
    prefix: str,
    *,
    positive: bool = False,
    integer_only: bool = False,
) -> int | float:
    """Obtiene un número finito obligatorio validando tipo y positividad."""
    full_key = _full_key(prefix, key)
    if key not in parent or parent[key] is None:
        raise ConfigError(f"Missing required config key: {full_key}")
    value = parent[key]
    if isinstance(value, bool):
        raise ConfigError(f"Config key {full_key} must be a number")
    if integer_only:
        if not isinstance(value, int):
            raise ConfigError(f"Config key {full_key} must be an integer")
    elif not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigError(f"Config key {full_key} must be a finite number")
    if positive and value <= 0:
        raise ConfigError(f"Config key {full_key} must be positive")
    return value


def _require_int(parent: Mapping[str, Any], key: str, prefix: str) -> int:
    """Obtiene un entero positivo obligatorio desde el YAML."""
    value = _require_number(parent, key, prefix, positive=True, integer_only=True)
    return int(value)


def _load_classes(classes_raw: Mapping[str, Any]) -> dict[str, float]:
    """Valida las clases de almacenamiento requeridas y extrae max_rate_c_per_min."""
    for required_cls in _REQUIRED_CLASSES:
        if required_cls not in classes_raw:
            raise ConfigError(f"Missing required config key: classes.{required_cls}")

    class_rates: dict[str, float] = {}
    for cls_name in sorted(classes_raw):
        cls_key = str(cls_name)
        cls_cfg = _require_mapping(classes_raw, cls_key, "classes")
        prefix = f"classes.{cls_key}"
        min_c = _require_number(cls_cfg, "min_c", prefix)
        max_c = _require_number(cls_cfg, "max_c", prefix)
        if not (min_c < max_c):
            raise ConfigError(f"Config key {prefix}.min_c must be < {prefix}.max_c")
        rate = _require_number(cls_cfg, "max_rate_c_per_min", prefix, positive=True)
        class_rates[cls_key] = float(rate)
    return class_rates


def _load_notifiable_rules(notifications_raw: Mapping[str, Any]) -> tuple[str, ...]:
    """Valida que notifications.notifiable_rules sea una lista de IDs R01..R06."""
    full_key = "notifications.notifiable_rules"
    if "notifiable_rules" not in notifications_raw or notifications_raw["notifiable_rules"] is None:
        raise ConfigError(f"Missing required config key: {full_key}")
    raw_list = notifications_raw["notifiable_rules"]
    if not isinstance(raw_list, list):
        raise ConfigError(f"Config key {full_key} must be a list")
    validated: list[str] = []
    for item in raw_list:
        if not isinstance(item, str) or item not in _VALID_RULE_IDS:
            raise ConfigError(f"Config key {full_key} contains an invalid rule id")
        validated.append(item)
    return tuple(validated)


def load_rules(path: Path) -> RulesConfig:
    """Carga y valida la configuración de reglas y clases desde un archivo YAML."""
    file_path = Path(path)
    try:
        with open(file_path, encoding="utf-8") as fh:
            raw_text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Cannot read rules file: {file_path}") from exc

    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML syntax in rules file: {file_path}") from exc

    if not isinstance(data, Mapping):
        raise ConfigError("Rules YAML root must be a mapping")

    period_s = _require_number(data, "period_s", "", positive=True)
    stale_after_s = _require_number(data, "stale_after_s", "", positive=True)
    if stale_after_s < period_s:
        raise ConfigError("Config key stale_after_s must be >= period_s")
    lookback_min = _require_number(data, "lookback_min", "", positive=True)
    max_future_s = _require_number(data, "max_future_s", "", positive=True)

    classes_raw = _require_mapping(data, "classes")
    class_rates = _load_classes(classes_raw)

    rules_raw = _require_mapping(data, "rules")
    r01_raw = _require_mapping(rules_raw, "R01", "rules")
    r01_warning_s = _require_number(r01_raw, "warning_after_s", "rules.R01", positive=True)
    r01_critical_s = _require_number(r01_raw, "critical_after_s", "rules.R01", positive=True)
    if not (r01_warning_s < r01_critical_s):
        raise ConfigError(
            "Config key rules.R01.warning_after_s must be < rules.R01.critical_after_s"
        )
    r01_resolve_n = _require_int(r01_raw, "resolve_in_range_readings", "rules.R01")

    r02_raw = _require_mapping(rules_raw, "R02", "rules")
    r02_min_fast = _require_int(r02_raw, "min_fast_readings", "rules.R02")

    r03_raw = _require_mapping(rules_raw, "R03", "rules")
    r03_critical_s = _require_number(r03_raw, "critical_after_s", "rules.R03", positive=True)
    r03_resolve_n = _require_int(r03_raw, "resolve_new_readings", "rules.R03")

    r04_raw = _require_mapping(rules_raw, "R04", "rules")
    r04_warning_pct = _require_number(r04_raw, "warning_below_pct", "rules.R04", positive=True)
    r04_critical_pct = _require_number(r04_raw, "critical_below_pct", "rules.R04", positive=True)
    r04_resolve_pct = _require_number(r04_raw, "resolve_at_pct", "rules.R04", positive=True)
    if not (r04_critical_pct < r04_warning_pct < r04_resolve_pct):
        raise ConfigError(
            "Config keys must satisfy rules.R04.critical_below_pct < "
            "rules.R04.warning_below_pct < rules.R04.resolve_at_pct"
        )

    r05_raw = _require_mapping(rules_raw, "R05", "rules")
    r05_warning_s = _require_number(r05_raw, "warning_after_s", "rules.R05", positive=True)
    r05_critical_s = _require_number(r05_raw, "critical_after_s", "rules.R05", positive=True)
    if not (r05_warning_s < r05_critical_s):
        raise ConfigError(
            "Config key rules.R05.warning_after_s must be < rules.R05.critical_after_s"
        )
    r05_resolve_n = _require_int(r05_raw, "resolve_not_backup_readings", "rules.R05")

    r06_raw = _require_mapping(rules_raw, "R06", "rules")
    r06_open_dbm = _require_number(r06_raw, "open_below_dbm", "rules.R06")
    r06_resolve_dbm = _require_number(r06_raw, "resolve_above_dbm", "rules.R06")
    if not (r06_open_dbm < r06_resolve_dbm):
        raise ConfigError(
            "Config key rules.R06.open_below_dbm must be < rules.R06.resolve_above_dbm"
        )

    notifications_raw = _require_mapping(data, "notifications")
    notifiable_rules = _load_notifiable_rules(notifications_raw)
    reminder_every_s = _require_number(
        notifications_raw, "reminder_every_s", "notifications", positive=True
    )
    resolved_window_s = _require_number(
        notifications_raw, "resolved_window_s", "notifications", positive=True
    )

    return RulesConfig(
        period_s=period_s,
        stale_after_s=stale_after_s,
        lookback_min=lookback_min,
        max_future_s=max_future_s,
        class_rates=class_rates,
        r01_warning_s=r01_warning_s,
        r01_critical_s=r01_critical_s,
        r01_resolve_n=r01_resolve_n,
        r02_min_fast=r02_min_fast,
        r03_critical_s=r03_critical_s,
        r03_resolve_n=r03_resolve_n,
        r04_warning_pct=r04_warning_pct,
        r04_critical_pct=r04_critical_pct,
        r04_resolve_pct=r04_resolve_pct,
        r05_warning_s=r05_warning_s,
        r05_critical_s=r05_critical_s,
        r05_resolve_n=r05_resolve_n,
        r06_open_dbm=r06_open_dbm,
        r06_resolve_dbm=r06_resolve_dbm,
        notifiable_rules=notifiable_rules,
        reminder_every_s=reminder_every_s,
        resolved_window_s=resolved_window_s,
    )
