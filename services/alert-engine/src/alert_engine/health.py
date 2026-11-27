"""Latido en disco y comprobación de vida para el healthcheck de Docker."""

import math
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

DEFAULT_HEARTBEAT_PATH = Path("/", "tmp", "alert-engine.alive")


class Heartbeat:
    """Escritor atómico del fichero de latido tras cada tick exitoso."""

    def __init__(
        self,
        path: Path = DEFAULT_HEARTBEAT_PATH,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Configura la ruta del fichero y el reloj de pared a registrar."""
        self._path = path
        self._clock = clock

    def beat(self) -> None:
        """Escribe la marca temporal actual en texto de forma atómica."""
        now = self._clock()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_name(f".{self._path.name}.tmp")
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(f"{now:.6f}\n")
        tmp_path.replace(self._path)


def is_alive(
    path: Path = DEFAULT_HEARTBEAT_PATH,
    max_age_s: float = 60.0,
    clock: Callable[[], float] = time.time,
) -> bool:
    """Devuelve True si el latido existe y tiene una antigüedad <= max_age_s."""
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    try:
        recorded_ts = float(raw)
    except ValueError:
        return False
    if not math.isfinite(recorded_ts):
        return False
    return (clock() - recorded_ts) <= max_age_s


def main() -> int:
    """Punto de entrada CLI para comprobar el latido del motor de alertas."""
    raw_path = os.environ.get("HEARTBEAT_PATH", "").strip()
    target_path = Path(raw_path) if raw_path else DEFAULT_HEARTBEAT_PATH
    return 0 if is_alive(target_path) else 1


if __name__ == "__main__":
    sys.exit(main())
