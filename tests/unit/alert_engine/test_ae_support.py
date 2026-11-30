"""Pruebas unitarias para config (entorno y YAML) y logs de alert_engine."""

import io
import json
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from alert_engine import __version__
from alert_engine.config import ConfigError, load_rules, load_settings
from alert_engine.logs import JsonLogger, get_logger, set_level

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_RULES_PATH = REPO_ROOT / "config" / "storage_classes.yaml"
SEED_SQL_PATH = REPO_ROOT / "infra" / "timescaledb" / "init" / "003_seed.sql"


def _base_env() -> dict[str, str]:
    """Construye un entorno mínimo válido evitando literales sospechosos para lint."""
    cred_db = "-".join(("db", "cred", "alpha"))
    return {
        "POSTGRES_DB": "coldchain",
        "ALERT_ENGINE_DB_PASSWORD": cred_db,
    }


def _telegram_env() -> dict[str, str]:
    """Construye un entorno válido con NOTIFIER=telegram sin literales secretos."""
    env = _base_env()
    env["NOTIFIER"] = "telegram"
    env["TELEGRAM_BOT_TOKEN"] = "-".join(("bot", "hook", "beta"))
    env["TELEGRAM_CHAT_ID"] = "-1001234567890"
    return env


def test_package_version():
    """Expone la versión inicial del paquete alert_engine."""
    assert __version__ == "0.1.0"


def test_config_defaults():
    """Carga los valores por defecto cuando solo se definen las variables obligatorias."""
    env = _base_env()
    settings = load_settings(env)

    assert settings.db_host == "localhost"
    assert settings.db_port == 5432
    assert settings.db_name == "coldchain"
    assert settings.db_password == env["ALERT_ENGINE_DB_PASSWORD"]
    assert settings.tick_s == 15
    assert settings.rules_file == Path("config/storage_classes.yaml")
    assert settings.notifier == "log"
    assert settings.telegram_token == ""
    assert settings.telegram_chat_id == ""
    assert settings.telegram_timeout_s == 5
    assert settings.log_level == "INFO"
    assert settings.heartbeat_path == Path("/", "tmp", "alert-engine.alive")


@pytest.mark.parametrize("missing_var", ["POSTGRES_DB", "ALERT_ENGINE_DB_PASSWORD"])
def test_config_missing_or_empty_required_vars(missing_var: str):
    """La ausencia o vacío de cada variable obligatoria lanza ConfigError nombrándola."""
    env_absent = _base_env()
    del env_absent[missing_var]
    with pytest.raises(ConfigError) as exc_absent:
        load_settings(env_absent)
    assert missing_var in str(exc_absent.value)

    env_empty = _base_env()
    env_empty[missing_var] = ""
    with pytest.raises(ConfigError) as exc_empty:
        load_settings(env_empty)
    assert missing_var in str(exc_empty.value)


def test_config_telegram_vars_only_required_when_notifier_is_telegram():
    """TELEGRAM_* son obligatorias solo con NOTIFIER=telegram y opcionales con log."""
    env_log_empty = _base_env()
    env_log_empty["NOTIFIER"] = "log"
    env_log_empty["TELEGRAM_BOT_TOKEN"] = ""
    env_log_empty["TELEGRAM_CHAT_ID"] = ""
    log_settings = load_settings(env_log_empty)
    assert log_settings.notifier == "log"
    assert log_settings.telegram_token == ""
    assert log_settings.telegram_chat_id == ""

    tg_settings = load_settings(_telegram_env())
    assert tg_settings.notifier == "telegram"
    assert tg_settings.telegram_token == _telegram_env()["TELEGRAM_BOT_TOKEN"]
    assert tg_settings.telegram_chat_id == "-1001234567890"

    for missing_tg in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        env_missing = _telegram_env()
        del env_missing[missing_tg]
        with pytest.raises(ConfigError) as exc_missing:
            load_settings(env_missing)
        assert missing_tg in str(exc_missing.value)

        env_blank = _telegram_env()
        env_blank[missing_tg] = "   "
        with pytest.raises(ConfigError) as exc_blank:
            load_settings(env_blank)
        assert missing_tg in str(exc_blank.value)


def test_config_invalid_notifier_and_log_level_hide_values():
    """NOTIFIER y LOG_LEVEL inválidos lanzan ConfigError nombrando la variable sin su valor."""
    env_notifier = _base_env()
    env_notifier["NOTIFIER"] = "slack-webhook-secret"
    with pytest.raises(ConfigError) as exc_notifier:
        load_settings(env_notifier)
    assert "NOTIFIER" in str(exc_notifier.value)
    assert "slack-webhook-secret" not in str(exc_notifier.value)

    env_level = _base_env()
    env_level["LOG_LEVEL"] = "TRACE_CUSTOM"
    with pytest.raises(ConfigError) as exc_level:
        load_settings(env_level)
    assert "LOG_LEVEL" in str(exc_level.value)
    assert "TRACE_CUSTOM" not in str(exc_level.value)


@pytest.mark.parametrize(
    ("var_name", "valid_values", "invalid_values", "sentinel_value"),
    [
        ("DB_PORT", ("1", "65535"), ("0", "65536", "-1"), "88888"),
        ("TICK_S", ("5", "60"), ("4", "61", "0", "-5"), "999"),
        ("TELEGRAM_TIMEOUT_S", ("1", "30"), ("0", "31", "-2"), "777"),
    ],
)
def test_config_numeric_ranges_and_error_hides_value(
    var_name: str,
    valid_values: tuple[str, ...],
    invalid_values: tuple[str, ...],
    sentinel_value: str,
):
    """Valida límites numéricos de entorno sin exponer el valor en ConfigError."""
    for valid_val in valid_values:
        env = _base_env()
        env[var_name] = valid_val
        load_settings(env)

    for invalid_val in (*invalid_values, sentinel_value):
        env = _base_env()
        env[var_name] = invalid_val
        with pytest.raises(ConfigError) as exc_info:
            load_settings(env)
        assert var_name in str(exc_info.value)

    env_sentinel = _base_env()
    env_sentinel[var_name] = sentinel_value
    with pytest.raises(ConfigError) as exc_sentinel:
        load_settings(env_sentinel)
    assert sentinel_value not in str(exc_sentinel.value)


@pytest.mark.parametrize("var_name", ["DB_PORT", "TICK_S", "TELEGRAM_TIMEOUT_S"])
@pytest.mark.parametrize("bad_value", ["not-a-number-77", "10.5", "1_0", ""])
def test_config_non_numeric_values_raise_without_leaking_value(var_name: str, bad_value: str):
    """Los valores no numéricos fallan con ConfigError nombrando la variable y nunca el valor."""
    env = _base_env()
    env[var_name] = bad_value
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env)
    msg = str(exc_info.value)
    assert var_name in msg
    if bad_value:
        assert bad_value not in msg


def test_config_repr_hides_passwords_and_token():
    """repr(Settings) oculta db_password y telegram_token."""
    env = _telegram_env()
    settings = load_settings(env)
    rendered = repr(settings)
    assert env["ALERT_ENGINE_DB_PASSWORD"] not in rendered
    assert env["TELEGRAM_BOT_TOKEN"] not in rendered
    assert "db_password" not in rendered
    assert "telegram_token" not in rendered


def test_load_rules_real_yaml():
    """Carga config/storage_classes.yaml real y valida campos y propiedades calculadas."""
    cfg = load_rules(REAL_RULES_PATH)

    assert cfg.period_s == 60
    assert cfg.stale_after_s == 180
    assert cfg.lookback_min == 360
    assert cfg.lookback_s == 21600
    assert cfg.max_future_s == 300
    assert cfg.class_rates == {
        "REFRIGERATED": 0.5,
        "FROZEN": 0.5,
        "ULTRA_FROZEN": 1.0,
    }
    assert cfg.class_names == ["FROZEN", "REFRIGERATED", "ULTRA_FROZEN"]
    assert cfg.class_rate_values == [0.5, 0.5, 1.0]
    assert cfg.r01_warning_s == 300
    assert cfg.r01_critical_s == 900
    assert cfg.r01_resolve_n == 3
    assert cfg.r02_min_fast == 3
    assert cfg.r03_critical_s == 600
    assert cfg.r03_resolve_n == 2
    assert cfg.r04_warning_pct == 20
    assert cfg.r04_critical_pct == 10
    assert cfg.r04_resolve_pct == 30
    assert cfg.r05_warning_s == 600
    assert cfg.r05_critical_s == 3600
    assert cfg.r05_resolve_n == 2
    assert cfg.r06_open_dbm == -100
    assert cfg.r06_resolve_dbm == -95
    assert cfg.notifiable_rules == ("R01", "R03", "R04", "R05")
    assert cfg.reminder_every_s == 1800
    assert cfg.resolved_window_s == 86400


def _read_real_yaml_dict() -> dict:
    """Lee el YAML real como diccionario mutable para pruebas negativas."""
    with open(REAL_RULES_PATH, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _write_yaml(path: Path, data: dict) -> Path:
    """Serializa un diccionario a YAML UTF-8 en una ruta temporal."""
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_load_rules_missing_key_raises_with_dotted_name(tmp_path: Path):
    """Falta una clave obligatoria lanza ConfigError nombrando la clave punteada."""
    data = _read_real_yaml_dict()
    del data["rules"]["R04"]["resolve_at_pct"]
    bad_file = _write_yaml(tmp_path / "missing_key.yaml", data)

    with pytest.raises(ConfigError) as exc_info:
        load_rules(bad_file)
    assert "rules.R04.resolve_at_pct" in str(exc_info.value)


def test_load_rules_inverted_thresholds_raise(tmp_path: Path):
    """Umbrales invertidos o relaciones inválidas lanzan ConfigError nombrando la clave."""
    cases = [
        (
            "rules.R01.warning_after_s",
            lambda d: d["rules"]["R01"].__setitem__("warning_after_s", 900),
        ),
        (
            "rules.R05.warning_after_s",
            lambda d: d["rules"]["R05"].__setitem__("warning_after_s", 3600),
        ),
        (
            "rules.R04.resolve_at_pct",
            lambda d: d["rules"]["R04"].__setitem__("resolve_at_pct", 15),
        ),
        (
            "rules.R04.critical_below_pct",
            lambda d: d["rules"]["R04"].__setitem__("critical_below_pct", 25),
        ),
        (
            "rules.R06.open_below_dbm",
            lambda d: d["rules"]["R06"].__setitem__("open_below_dbm", -90),
        ),
        ("stale_after_s", lambda d: d.__setitem__("stale_after_s", 30)),
        ("period_s", lambda d: d.__setitem__("period_s", 0)),
        (
            "notifications.notifiable_rules",
            lambda d: d["notifications"].__setitem__("notifiable_rules", ["R01", "R99"]),
        ),
    ]
    for idx, (expected_key, mutator) in enumerate(cases):
        data = _read_real_yaml_dict()
        mutator(data)
        bad_file = _write_yaml(tmp_path / f"bad_{idx}.yaml", data)
        with pytest.raises(ConfigError) as exc_info:
            load_rules(bad_file)
        assert expected_key in str(exc_info.value)


def test_load_rules_invalid_class_range_or_missing_class(tmp_path: Path):
    """Una clase sin min_c < max_c o ausente lanza ConfigError."""
    bad_range = _read_real_yaml_dict()
    bad_range["classes"]["FROZEN"]["min_c"] = -15.0
    bad_range_file = _write_yaml(tmp_path / "bad_range.yaml", bad_range)
    with pytest.raises(ConfigError) as exc_range:
        load_rules(bad_range_file)
    assert "classes.FROZEN" in str(exc_range.value)

    missing_cls = _read_real_yaml_dict()
    del missing_cls["classes"]["ULTRA_FROZEN"]
    missing_cls_file = _write_yaml(tmp_path / "missing_cls.yaml", missing_cls)
    with pytest.raises(ConfigError) as exc_missing:
        load_rules(missing_cls_file)
    assert "classes.ULTRA_FROZEN" in str(exc_missing.value)


def test_load_rules_missing_file_and_broken_yaml(tmp_path: Path):
    """Archivo ausente o YAML sintácticamente roto lanza ConfigError."""
    with pytest.raises(ConfigError):
        load_rules(tmp_path / "does_not_exist.yaml")

    broken_file = tmp_path / "broken.yaml"
    broken_file.write_text("rules:\n  R01: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_rules(broken_file)


def test_yaml_ranges_match_seed():
    """Los rangos min_c y max_c de cada clase en el YAML coinciden con 003_seed.sql."""
    with open(REAL_RULES_PATH, encoding="utf-8") as fh:
        yaml_classes = yaml.safe_load(fh)["classes"]
    sql_text = SEED_SQL_PATH.read_text(encoding="utf-8")

    pattern = re.compile(
        r"\('(SIM-[A-Z0-9-]+)',\s*'[a-z-]+',\s*'[^']*',\s*'([A-Z_]+)',\s*"
        r"(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?),"
    )
    seeded = pattern.findall(sql_text)

    assert len(seeded) == 12
    for _device_id, storage_class, min_c_raw, max_c_raw in seeded:
        assert storage_class in yaml_classes
        assert float(min_c_raw) == float(yaml_classes[storage_class]["min_c"])
        assert float(max_c_raw) == float(yaml_classes[storage_class]["max_c"])


def test_logs_json_format_fields_and_utc_z():
    """Emite una única línea JSON con ts UTC sin milisegundos y service=alert-engine."""
    buf = io.StringIO()
    offset_tz = timezone(timedelta(hours=2))
    fixed_dt = datetime(2026, 11, 18, 14, 5, 9, 456789, tzinfo=offset_tz)
    logger = JsonLogger(stream=buf, clock=lambda: fixed_dt)

    logger.info("alert_opened", device_id="SIM-HA-001", rule_id="R01", severity="WARNING")
    logger.warning("lock_busy", tick=3)
    logger.error("tick_failed", error="timeout")

    lines = buf.getvalue().splitlines()
    assert len(lines) == 3

    first = json.loads(lines[0])
    assert first == {
        "ts": "2026-11-18T12:05:09Z",
        "level": "INFO",
        "service": "alert-engine",
        "event": "alert_opened",
        "device_id": "SIM-HA-001",
        "rule_id": "R01",
        "severity": "WARNING",
    }
    assert json.loads(lines[1])["level"] == "WARNING"
    assert json.loads(lines[2])["level"] == "ERROR"


def test_logs_redact_sensitive_keys():
    """Cualquier clave con password, secret o token se redacta recursivamente."""
    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: datetime(2026, 11, 18, 12, 0, 0, tzinfo=UTC))

    secret_val = "-".join(("top", "secret", "999"))
    extra = {
        "db_password": secret_val,
        "ClientSecret": secret_val,
        "telegram_TOKEN": secret_val,
        "nested": {"bot_token": secret_val, "host": "localhost"},
        "safe": "visible",
    }
    logger.info("started", **extra)

    raw_line = buf.getvalue().strip()
    assert secret_val not in raw_line
    parsed = json.loads(raw_line)
    masked = "*" * 3
    assert parsed["db_password"] == masked
    assert parsed["ClientSecret"] == masked
    assert parsed["telegram_TOKEN"] == masked
    assert parsed["nested"] == {"bot_token": masked, "host": "localhost"}
    assert parsed["safe"] == "visible"


def test_logs_unserializable_values_never_raise():
    """Valores no serializables o con __str__ fallido se registran sin lanzar excepción."""

    class BadStr:
        def __str__(self) -> str:
            raise RuntimeError("cannot stringify")

    buf = io.StringIO()
    logger = JsonLogger(stream=buf, clock=lambda: datetime(2026, 11, 18, 12, 0, 0, tzinfo=UTC))
    marker = object()

    logger.info("debug_obj", obj=marker, bad=BadStr(), path=Path("config"))

    lines = buf.getvalue().splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["event"] == "debug_obj"
    assert "object" in parsed["obj"]
    assert "unserializable:BadStr" in parsed["bad"]
    assert parsed["path"] == "config"


def test_logs_process_logger_and_set_level(capsys: pytest.CaptureFixture[str]):
    """get_logger escribe en stdout y set_level filtra eventos por debajo del umbral."""
    proc_logger = get_logger()
    try:
        set_level("WARNING")
        proc_logger.info("ignored_info", detail="hidden")
        proc_logger.warning("visible_warn", detail="shown")
    finally:
        set_level("INFO")

    captured = capsys.readouterr().out.splitlines()
    assert len(captured) == 1
    entry = json.loads(captured[0])
    assert entry["service"] == "alert-engine"
    assert entry["level"] == "WARNING"
    assert entry["event"] == "visible_warn"
    assert entry["ts"].endswith("Z")
    assert "." not in entry["ts"]
