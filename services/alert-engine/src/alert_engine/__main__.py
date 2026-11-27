"""Punto de ejecución como módulo: python -m alert_engine."""

import sys

from alert_engine.app import main

if __name__ == "__main__":
    sys.exit(main())
