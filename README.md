# ColdChain Monitor

[![CI](https://github.com/GSJL06/iot-cold-chain-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/GSJL06/iot-cold-chain-monitor/actions/workflows/ci.yml)

Plataforma IoT de monitoreo de cadena de frío: un simulador de dispositivos publica telemetría por MQTT, un ingestor la valida y la guarda en TimescaleDB, y un motor de alertas evalúa reglas de temperatura y silencio de dispositivos y avisa por log o Telegram. Proyecto de portafolio.

**Stack:** Python 3.12 · MQTT (Eclipse Mosquitto 2.0) · TimescaleDB 2.32 (PostgreSQL 17) · Docker Compose · pytest · Ruff · GitHub Actions.

## Estado

| Fase | Contenido | Estado |
|---|---|---|
| 1–3 | Arquitectura, contrato MQTT, stack, prácticas de ingeniería y CI | Completadas |
| 4A | Infraestructura: Mosquitto con ACL, TimescaleDB con esquema y roles | Completada |
| 4B | Simulador determinista de dispositivos | Completada |
| 4C | Ingestor MQTT → TimescaleDB | Completada |
| 4D | Motor de alertas (reglas R01–R06) | Completada |
| 4E | API y dashboards Grafana | Pendiente |
| 4F | Cierre, métricas y release `v0.1.0` | Pendiente |

Todavía no hay API, dashboards ni release publicada. Las métricas medidas hasta ahora están en [Resultados medidos](#resultados-medidos).

## Problema

Vacunas, biológicos y reactivos deben mantenerse dentro de un rango de temperatura (por ejemplo, 2–8 °C en refrigeración). Una excursión no detectada a tiempo implica pérdida de producto e incumplimiento de las buenas prácticas de distribución (GDP).

1. **Falsas alarmas.** Una puerta abierta 90 segundos dispara el mismo aviso que un compresor averiado. El equipo aprende a ignorar las alertas.
2. **Fallos silenciosos.** Un nodo que deja de transmitir no genera ninguna alarma de temperatura: "sin alertas" parece "todo bien".

## Arquitectura

Consulta la documentación técnica detallada en [docs/architecture.md](docs/architecture.md).

## Cómo ejecutar

### Requisitos

- Git.
- Docker con Compose v2.
- Python 3.12 o superior (para los scripts de verificación y las pruebas).

### Quickstart

1. Clona el repositorio e instala las dependencias de los scripts y las pruebas:

   ```bash
   git clone https://github.com/GSJL06/iot-cold-chain-monitor.git
   cd iot-cold-chain-monitor
   python -m venv .venv
   source .venv/bin/activate        # en Windows: .venv\Scripts\activate
   pip install -r requirements-dev.txt
   ```

2. Genera `.env` con secretos aleatorios (no se versiona):

   ```bash
   python scripts/init_env.py
   ```

3. Genera el archivo de usuarios de Mosquitto (`infra/mosquitto/passwd`, no se versiona). Usa Docker, así que debe estar en marcha:

   ```bash
   python scripts/gen_mosquitto_users.py
   ```

4. Levanta primero solo la base de datos y el broker:

   ```bash
   docker compose up -d timescaledb mosquitto
   docker compose ps
   ```

   Ambos deben aparecer como `healthy`. Los puertos 1883 (MQTT) y 5432 (PostgreSQL) se publican solo en `127.0.0.1`.

5. Verifica el broker antes de arrancar el ingestor por primera vez:

   ```bash
   python scripts/verify_broker.py   # autenticación, ACL y suscripción compartida: 6 de 6 PASS
   ```

   Mosquitto conserva la sesión persistente del ingestor. Si el ingestor ya se ejecutó alguna vez sobre el mismo volumen, la comprobación C3 (suscripción compartida) recibe menos de 20 mensajes aunque el ingestor esté parado. Para repetirla desde cero: `docker compose --profile sim down -v` y vuelve al paso 4.

6. Levanta el ingestor y el motor de alertas:

   ```bash
   docker compose up -d --build
   docker compose ps
   ```

   Servicios actuales: `timescaledb`, `mosquitto`, `ingestor` y `alert-engine`.

7. Arranca el simulador (perfil `sim`, escenario `demo` por defecto):

   ```bash
   docker compose --profile sim up -d simulator
   ```

   Si Docker responde `network ... not found` por un contenedor `simulator` de una ejecución anterior, usa `docker compose --profile sim up -d --force-recreate simulator`.

8. Espera unos 2 minutos y comprueba el pipeline y las alertas:

   ```bash
   python scripts/pipeline_health.py --minutes 2   # retraso de ingestión, p95, huecos de seq, rechazos
   python scripts/list_alerts.py                   # alertas activas y recientes
   ```

   Si el volumen de la base de datos viene de ejecuciones anteriores, el p95 de una ventana corta puede incluir mensajes antiguos que el ingestor recibe al reconectarse; vuelve a ejecutarlo pasados unos minutos.

9. Para detener todo y conservar los datos: `docker compose --profile sim down`. Para borrar también los volúmenes: `docker compose --profile sim down -v`.

Las notificaciones usan `NOTIFIER=log` por defecto. Para recibirlas en Telegram, define `NOTIFIER=telegram`, `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` en `.env`.

### Pruebas

Unitarias y de contrato (no necesitan servicios):

```bash
pytest -m "not integration"
```

Integración (necesitan TimescaleDB en marcha y `.env` generado; sin base de datos las pruebas se omiten):

```bash
docker compose up -d timescaledb
pytest -m integration
```

Calidad de código:

```bash
ruff check .
ruff format --check .
```

Más detalle por servicio: [simulador](services/simulator/README.md), [ingestor](services/ingestor/README.md), [motor de alertas](services/alert-engine/README.md).

## Resultados medidos

Valores de [docs/metrics.md](docs/metrics.md), donde cada fila indica el comando que la reproduce y su evidencia. Datos sintéticos.

| Objetivo | Valor medido |
|---|---|
| Recall en 24 h simuladas (objetivo 100 %) | 10 de 10 (100 %) |
| Precisión en 24 h simuladas (objetivo ≥ 90 %) | 14 de 14 (100 %) |
| Alerta abierta tras cumplirse la condición (objetivo ≤ 30 s) | 14 s de latencia máxima |
| p95 publicación → fila a 20 msg/s (objetivo < 2 s) | 0,257 s (1200 de 1200 mensajes, 0 perdidos) |
| 0 huecos de `seq` en 1 h | pendiente (0 huecos en una ventana de 5 min con el ingestor parado 45 s) |
| Cobertura en `alert-engine` (objetivo ≥ 70 %) | 88 % |
| Stack arriba en ≤ 3 min desde un clon limpio | pendiente |

### Evidencia de una alerta real

Notificaciones del motor de alertas recibidas en Telegram durante una ejecución con datos simulados ([captura](docs/evidence/4d-telegram.png); también [escalada](docs/evidence/4d-telegram-escalada.png)):

![Alertas de ColdChain Monitor en Telegram](docs/evidence/4d-telegram.png)

## Estructura del repositorio

```text
.
├── .github/
│   ├── workflows/ci.yml
│   ├── dependabot.yml
│   └── pull_request_template.md
├── config/
│   ├── scenarios/                  # baseline, demo, validation_24h
│   ├── fleet.yaml
│   ├── scenario_catalog.yaml
│   ├── storage_classes.yaml
│   └── thermal_models.yaml
├── docs/
│   ├── adr/                        # ADR 0001 a 0007
│   ├── evidence/                   # salidas de verificación y capturas por fase
│   ├── alert-engine-design.md
│   ├── alert-rules.md
│   ├── architecture.md
│   ├── engineering-practices.md
│   ├── ingestor-design.md
│   ├── metrics.md
│   ├── mqtt-contract.md
│   ├── mvp-plan.md
│   ├── simulator-design.md
│   ├── stack.md
│   ├── threat-model.md
│   └── versions.md
├── examples/
│   ├── status/                     # payloads status.v1 válidos e inválidos
│   └── telemetry/                  # payloads telemetry.v1 válidos e inválidos
├── infra/
│   ├── grafana/                    # planificado (solo .gitkeep)
│   ├── mosquitto/                  # configuración y ACL
│   └── timescaledb/init/           # esquema, roles, datos semilla y políticas
├── schemas/
│   ├── status.v1.schema.json
│   └── telemetry.v1.schema.json
├── scripts/                        # init_env, gen_mosquitto_users, verify_*, pipeline_health, list_alerts, load_test, watch_telemetry
├── services/
│   ├── alert-engine/
│   ├── ingestor/
│   ├── simulator/
│   ├── api/                        # planificado (solo .gitkeep y requirements.txt)
│   └── analytics/                  # planificado (solo .gitkeep y requirements.txt)
├── tests/
│   ├── contract/
│   ├── integration/
│   └── unit/
├── .env.example
├── CHANGELOG.md
├── docker-compose.yml
├── LICENSE
├── pytest.ini
├── requirements-dev.txt
├── ruff.toml
├── SECURITY.md
└── README.md
```

## Documentación

- [Arquitectura](docs/architecture.md)
- [Plan del MVP por fases](docs/mvp-plan.md)
- [Métricas medidas](docs/metrics.md)
- [Contrato MQTT](docs/mqtt-contract.md)
- [Reglas de alertas](docs/alert-rules.md)
- [Diseño del simulador](docs/simulator-design.md) y [servicio](services/simulator/README.md)
- [Diseño del ingestor](docs/ingestor-design.md) y [servicio](services/ingestor/README.md)
- [Diseño del motor de alertas](docs/alert-engine-design.md) y [servicio](services/alert-engine/README.md)
- [Stack tecnológico](docs/stack.md)
- [Versiones fijadas](docs/versions.md)
- [Prácticas de ingeniería](docs/engineering-practices.md)
- [Modelo de amenazas](docs/threat-model.md)
- [Registro de cambios](CHANGELOG.md)
- Decisiones de arquitectura (ADR):
  - [0001 — Arquitectura base](docs/adr/0001-arquitectura-base.md)
  - [0002 — Stack tecnológico](docs/adr/0002-stack-tecnologico.md)
  - [0003 — Prácticas de ingeniería](docs/adr/0003-practicas-ingenieria.md)
  - [0004 — Plan del MVP por fases](docs/adr/0004-plan-mvp-por-fases.md)
  - [0005 — Simulador determinista](docs/adr/0005-simulador-determinista.md)
  - [0006 — Ingestor at-least-once](docs/adr/0006-ingestor-at-least-once.md)
  - [0007 — Motor de alertas](docs/adr/0007-motor-de-alertas.md)

## Aviso

Proyecto independiente. Datos 100% sintéticos. No contiene código, datos ni credenciales de empleadores o clientes.

## Licencia

Ver archivo LICENSE.
