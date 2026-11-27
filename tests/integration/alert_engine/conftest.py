"""Fixtures de integración para alert_engine con PostgreSQL real y ROLLBACK."""

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

import psycopg
import pytest
from alert_engine.config import RulesConfig, load_rules
from alert_engine.engine import Store
from alert_engine.store import PgStore
from psycopg.conninfo import make_conninfo

REPO_ROOT = Path(__file__).resolve().parents[3]
ENV_PATH = REPO_ROOT / ".env"
RULES_PATH = REPO_ROOT / "config" / "storage_classes.yaml"
_T = TypeVar("_T")


class _ForceRollback(Exception):
    """Excepción interna para revertir cada prueba de integración al finalizar."""


def _parse_simple_env(path: Path) -> dict[str, str]:
    """Lee variables clave=valor desde .env sin dependencias externas."""
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, raw_val = stripped.partition("=")
        k = key.strip()
        v = raw_val.strip()
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1]
        result[k] = v
    return result


class RollbackDb:
    """Adaptador Db que ejecuta fn como rol alert_engine dentro de un savepoint."""

    def __init__(self, conn: psycopg.Connection[Any], cfg: RulesConfig) -> None:
        self.conn = conn
        self._cfg = cfg

    def run(self, fn: Callable[[Store], _T]) -> _T:
        """Ejecuta fn con SET ROLE alert_engine y restaura el rol administrador."""
        try:
            with self.conn.transaction():
                with self.conn.cursor() as cur:
                    cur.execute("SET ROLE alert_engine")
                return fn(PgStore(self.conn, self._cfg))
        finally:
            with self.conn.cursor() as cur:
                cur.execute("RESET ROLE")


@pytest.fixture(scope="session")
def rules_cfg() -> RulesConfig:
    """Carga la configuración real config/storage_classes.yaml."""
    return load_rules(RULES_PATH)


@pytest.fixture
def rollback_db(rules_cfg: RulesConfig) -> Iterator[RollbackDb]:
    """Conecta como administrador, limpia alerts en la transacción y revierte al terminar."""
    env_file = _parse_simple_env(ENV_PATH)
    host = env_file.get("DB_HOST") or os.environ.get("DB_HOST", "localhost")
    if host == "localhost":
        host = "127.0.0.1"
    port = int(env_file.get("DB_PORT") or os.environ.get("DB_PORT", "5432"))
    dbname = env_file.get("POSTGRES_DB") or os.environ.get("POSTGRES_DB", "")
    user = env_file.get("POSTGRES_USER") or os.environ.get("POSTGRES_USER", "")
    password = env_file.get("POSTGRES_PASSWORD") or os.environ.get("POSTGRES_PASSWORD", "")

    if not dbname or not user or not password:
        pytest.skip("Missing POSTGRES_DB, POSTGRES_USER or POSTGRES_PASSWORD in .env/environment")

    conninfo = make_conninfo(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=password,
    )
    try:
        conn = psycopg.connect(conninfo, connect_timeout=3)
    except (psycopg.OperationalError, OSError) as exc:
        pytest.skip(f"PostgreSQL unavailable for integration tests: {type(exc).__name__}")

    with conn:
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM alerts")
                yield RollbackDb(conn, rules_cfg)
                raise _ForceRollback
        except _ForceRollback:
            pass
