# Motor de alertas (`alert-engine`)

Servicio encargado de evaluar periódicamente las lecturas de `readings` en TimescaleDB mediante [facts.sql](src/alert_engine/facts.sql), aplicar las reglas `R01`–`R06` con histéresis e idempotencia sobre `alerts`, y enviar avisos por log estructurado o Telegram.

Para la arquitectura completa, flujo de ticks, reglas y decisiones de diseño, consulta:
- [docs/alert-engine-design.md](../../docs/alert-engine-design.md)
- [docs/alert-rules.md](../../docs/alert-rules.md)
- [docs/adr/0007-motor-de-alertas.md](../../docs/adr/0007-motor-de-alertas.md)

---

## Variables de entorno

La especificación completa y los rangos válidos se detallan en [docs/alert-engine-design.md (sección 8)](../../docs/alert-engine-design.md#8-configuración).

| Variable | Obligatoria | Por defecto | Descripción |
|---|---|---|---|
| `POSTGRES_DB` | sí | — | Base de datos PostgreSQL/TimescaleDB |
| `ALERT_ENGINE_DB_PASSWORD` | sí | — | Contraseña del rol fijo `alert_engine` |
| `DB_HOST` | no | `localhost` | Host de base de datos (`timescaledb` en Compose) |
| `DB_PORT` | no | `5432` | Puerto de base de datos (1–65535) |
| `TICK_S` | no | `15` | Periodo entre evaluaciones en segundos (5–60) |
| `RULES_FILE` | no | `config/storage_classes.yaml` | Archivo YAML con umbrales (`/app/config/storage_classes.yaml` en contenedor) |
| `NOTIFIER` | no | `log` | Canal de aviso: `log` o `telegram` |
| `TELEGRAM_BOT_TOKEN` | si `NOTIFIER=telegram` | — | Token del bot (nunca se registra en logs ni errores) |
| `TELEGRAM_CHAT_ID` | si `NOTIFIER=telegram` | — | Identificador del chat destino |
| `TELEGRAM_TIMEOUT_S` | no | `5` | Timeout HTTP de Telegram en segundos (1–30) |
| `LOG_LEVEL` | no | `INFO` | Nivel mínimo de log (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`) |
| `HEARTBEAT_PATH` | no | `/tmp/alert-engine.alive` | Ruta del archivo de latido para el healthcheck |

---

## Ejecución, logs y salud

El servicio arranca por defecto junto al resto del stack:

```bash
docker compose up -d
```

### Ver logs y alertas

Emite una línea JSON por evento a `stdout` (sin secretos ni payloads crudos):

```bash
docker compose logs -f alert-engine
python scripts/list_alerts.py
```

### Comprobar salud del contenedor

El motor actualiza el latido tras cada tick sin error y Docker comprueba que tenga `<= 60 s`:

```bash
docker compose ps alert-engine
docker compose exec alert-engine python -m alert_engine.health
```

---

## Activar notificaciones por Telegram

Define en `.env` (sin comillas ni publicar valores reales):

```ini
NOTIFIER=telegram
TELEGRAM_BOT_TOKEN=<tu-token-de-bot>
TELEGRAM_CHAT_ID=<tu-chat-id>
```

Reinicia el servicio para aplicar la configuración:

```bash
docker compose up -d alert-engine
```

---

## Pruebas

### Pruebas unitarias (sin base de datos)

```bash
pytest tests/unit/alert_engine -q
```

### Pruebas de integración contra TimescaleDB (con `ROLLBACK`, incluye escenario de 24 h)

```bash
pytest -m integration tests/integration/alert_engine -s
```
