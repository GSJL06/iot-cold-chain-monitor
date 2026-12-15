# Diseño del motor de alertas — ColdChain Monitor

| | |
|---|---|
| Estado | Fase 4D — implementada; diseño v0.1 |
| Fecha | 2026-11-27 |
| Relacionados | `docs/alert-rules.md` (reglas y definiciones operativas), `docs/architecture.md` (secciones 6 y 8), `docs/engineering-practices.md` (secciones 3, 5 y 6), `docs/threat-model.md`, `docs/adr/0007-motor-de-alertas.md` |
| Configuración | `config/storage_classes.yaml` |
| Consulta de hechos | `services/alert-engine/src/alert_engine/facts.sql` |

## 1. Objetivo y garantías

El `alert-engine` convierte lecturas en alertas con ciclo de vida y avisa a quien está de guardia. Lee `readings`, escribe `alerts` y notifica por un canal intercambiable (log o Telegram).

| Garantía | Cómo se logra |
|---|---|
| **Una sola alerta activa por dispositivo y regla** | Índice único parcial `alerts_one_active_per_rule` de la base de datos y `INSERT ... ON CONFLICT DO NOTHING` |
| **Reiniciar no pierde ni duplica alertas ni avisos** | El estado vive en la base de datos (`alerts`); el motor no guarda estado propio que importe. Las marcas de aviso van en `alerts.context` y `last_notified_at` |
| **Alerta abierta ≤ 30 s después de cumplirse la condición** | Evaluación cada 15 s: retraso máximo de un tick (15 s medidos en el prototipo) más la latencia de ingestión (< 2 s) |
| **Falsas alarmas bajas** | R01 exige duración (5 min); histéresis en R04, R06 y en todas las resoluciones |
| **Un nodo mudo no pasa por «todo bien»** | R03 mide silencio con la hora del servidor; las demás reglas no opinan con datos obsoletos |
| **Un fallo del canal de aviso no pierde la alerta** | La alerta se confirma en la base de datos antes de avisar; el aviso se reintenta |

Semántica de aviso: *al menos una vez*. Si el proceso cae entre enviar y anotar el aviso, al volver se envía otra vez (sección 7).

## 2. Estructura

```
services/alert-engine/
├── Dockerfile
├── README.md
├── requirements.txt          (ya existe; se añade PyYAML)
└── src/alert_engine/
    ├── __init__.py
    ├── __main__.py           # python -m alert_engine
    ├── config.py             # variables de entorno y config/storage_classes.yaml
    ├── logs.py               # logs JSON, una línea por evento
    ├── rules.py              # decisión pura: hechos + alerta activa -> acción
    ├── notify.py             # avisos pendientes, formato, LogNotifier, TelegramNotifier
    ├── engine.py             # un tick: conciliar alertas y avisar
    ├── store.py              # SQL (funciones que reciben una conexión) y PgDb
    ├── facts.sql             # consulta de hechos (solo lectura)
    ├── evaluation.py         # evaluador de la validación (recall, precisión, latencia)
    ├── health.py             # latido y comprobación para Docker
    └── app.py                # bucle, señales y montaje
```

| Módulo | Depende de red o BD | Se prueba con |
|---|---|---|
| `config`, `logs`, `rules`, `evaluation`, `health` | No | pytest sin servicios |
| `notify` | Solo `TelegramNotifier` (HTTPS) | pytest con `httpx.MockTransport` |
| `engine` | No (recibe `Db` y `Notifier` falsos) | pytest sin servicios |
| `store`, `facts.sql` | Base de datos | pytest `-m integration` (transacción con `ROLLBACK`) |
| `app` | BD y canal de aviso | Verificación en vivo (sección 11) |

**Por qué hechos en SQL y decisión en Python.** El SQL calcula lo costoso (rachas, silencios, medias móviles) en una sola consulta. Las reglas, umbrales e histéresis son funciones puras de esos hechos: se prueban sin base de datos, se configuran por YAML y permiten medir la cobertura en CI, que no tiene base de datos. Ver ADR 0007.

## 3. Flujo de un tick

```mermaid
flowchart TD
    CL["reloj: now"] --> LK{"candado consultivo<br/>pg_try_advisory_xact_lock"}
    LK -->|"ocupado"| SK["omite el tick<br/>(otra instancia evalúa)"]
    LK -->|"libre"| FX["facts.sql<br/>1 fila por dispositivo"]
    FX --> DC["rules.decide()<br/>por dispositivo y regla"]
    AC["alertas activas<br/>(SELECT)"] --> DC
    DC -->|"abrir / escalar / resolver"| WR["escribe en alerts"]
    WR --> CM["COMMIT"]
    CM --> PN["candidatas a avisar<br/>pending_notifications()"]
    PN --> NT["Notifier.send()<br/>fuera de la transacción"]
    NT -->|"ok"| MK["marca el aviso<br/>(context + last_notified_at)"]
    NT -->|"error"| RB["reintento tras 60 s"]
```

1. `app` llama a `engine.tick(now)` cada `TICK_S` (15 s) con la hora del reloj. Las pruebas pasan horas simuladas.
2. La **primera transacción** toma el candado, calcula hechos, decide y escribe. Termina con `COMMIT`.
3. La **fase de avisos** va después, fuera de la transacción: nunca se mantiene abierta una conexión a la base de datos mientras se espera a Telegram.

## 4. Hechos (`facts.sql`)

Una consulta por tick, solo lectura, parametrizada con nombre. Devuelve **una fila por dispositivo que ya ha enviado alguna lectura visible**. Un dispositivo sin lecturas no genera filas ni alertas (sección 13).

**Visibilidad y relojes.** El motor solo conoce las lecturas con `received_at <= now`. Con `ts` mide duraciones (la diferencia entre dos `ts` del mismo dispositivo cancela su desfase de reloj); con `received_at` mide el silencio (reloj del servidor). Un dispositivo con el reloj 4 minutos adelantado o atrasado no produce un R03 falso. Se admiten lecturas con `ts` hasta 300 s en el futuro, el mismo límite del ingestor.

**Ventana.** `lookback_min` = 360: la consulta mira las últimas 6 h de lecturas de cada dispositivo. Una racha más larga se mide como mínimo 6 h (no cambia ninguna severidad, que se alcanza a los 15 min).

| Hecho | Significado | Lo usan |
|---|---|---|
| `latest_ts`, `latest_received_at` | `ts` y `received_at` de la última lectura (por `ts`) | contexto |
| `temp_c`, `battery_pct`, `rssi_dbm`, `on_backup_power` | Valores de la última lectura | R04, contexto |
| `silence_s` | `now − latest_received_at`, en segundos | R03 y datos frescos |
| `oor_since` | `ts` de la primera lectura de la racha actual fuera de `[min_c, max_c]`; nulo si la última está dentro | R01 |
| `in_range_n` | Lecturas consecutivas dentro de rango al final (0 si la última está fuera) | R01 (resolución) |
| `rate_n` | Pasos consecutivos al final con `\|ΔT\| / minutos > max_rate_c_per_min`. Un paso sobre un hueco de más de `stale_after_s` no cuenta | R02 |
| `since_gap_n` | Lecturas desde el último hueco de más de `stale_after_s` (la primera tras el hueco cuenta) | R03 (resolución) |
| `backup_since` | `ts` de la primera lectura de la racha actual con `on_backup_power = true`; nulo si la última es `false` | R05 |
| `no_backup_n` | Lecturas consecutivas con `false` al final | R05 (resolución) |
| `rssi_avg5`, `n5` | Media de `rssi_dbm` de las últimas 5 lecturas y cuántas hay (máx. 5) | R06 |

Resto de columnas: `device_id`, `site_id`, `site_name`, `label`, `storage_class`, `min_c`, `max_c` (para el contexto del aviso). El rango de cada dispositivo sale de la tabla `devices`.

## 5. Reglas (`rules.py`)

Todas las desigualdades son **estrictas** salvo donde se indica. Parámetros en `config/storage_classes.yaml`.

| Regla | Abre (severidad) | Escala | Se resuelve cuando | Notifica |
|---|---|---|---|---|
| R01 `TEMP_EXCURSION` | `oor_since` no nulo y `latest_ts − oor_since` **≥** 300 s: WARNING | **≥** 900 s: CRITICAL | `in_range_n` **≥** 3 | Sí |
| R02 `RAPID_CHANGE` | `rate_n` **≥** 3: INFO | — | `rate_n` = 0 | No |
| R03 `DEVICE_SILENT` | `silence_s` **>** 180: WARNING | `silence_s` **>** 600: CRITICAL | `silence_s` ≤ 180 y `since_gap_n` **≥** 2 | Sí |
| R04 `LOW_BATTERY` | `battery_pct` **<** 20: WARNING | **<** 10: CRITICAL | `battery_pct` **≥** 30 | Sí |
| R05 `POWER_ON_BACKUP` | `backup_since` no nulo y `latest_ts − backup_since` **≥** 600 s: WARNING | **≥** 3600 s: CRITICAL | `no_backup_n` **≥** 2 | Sí |
| R06 `WEAK_SIGNAL` | `n5` = 5 y `rssi_avg5` **<** −100: INFO | — | `n5` = 5 y `rssi_avg5` **>** −95 | No |

Algoritmo de `decide(regla, hechos, severidad_activa)`:

```
si la regla no es R03 y silence_s > stale_after_s:   devolver nada      # datos obsoletos: mantener
sev = severidad con la que se cumple la condición (o ninguna)
si no hay alerta activa:
    si sev: devolver ABRIR(sev)
si hay alerta activa:
    si sev y rango(sev) > rango(severidad_activa): devolver ESCALAR(sev)
    si no sev y se_resuelve(hechos):               devolver RESOLVER
    en otro caso:                                  devolver nada       # banda de histéresis
```

Consecuencias de diseño:

- **La severidad solo sube.** Una alerta CRITICAL no baja a WARNING mientras esté abierta; se resuelve o sigue. Evita avisos repetidos por una señal que oscila.
- **Banda de histéresis.** R04 abierta con batería entre 20 y 30 no se resuelve ni se vuelve a abrir. R06 igual entre −100 y −95.
- **Datos obsoletos.** Si el último dato recibido es de hace más de 180 s, R01, R02, R04, R05 y R06 mantienen su estado. Evita abrir o cerrar alertas con información vieja (por ejemplo, tras reiniciar el motor tras horas de parada). R03 se evalúa siempre.
- **Cuantización.** Con ticks de 15 s, una condición se detecta como mucho 15 s después de cumplirse.
- **R01 y R03 no se pisan.** R01 mide con la última lectura recibida y solo con datos frescos: un nodo que se calla no abre R01 con datos viejos; lo cubre R03.
- **Causa probable.** Al abrir R01, si el mismo dispositivo abrió R02 en los 10 min anteriores (en cualquier estado), el contexto incluye `probable_cause = "door_open_or_load"`.

### 5.1 Casos de prueba de la decisión (obligatorios en `test_ae_rules.py`)

Se valoran con hechos «frescos» (`silence_s` = 10) salvo indicación. «Activa» = severidad de la alerta ya abierta. Calculados con el prototipo de referencia.

| Regla | Caso | Activa | Resultado esperado |
|---|---|---|---|
| R01 | fuera de rango 299 s | — | nada |
| R01 | fuera de rango 300 s | — | ABRIR WARNING |
| R01 | fuera de rango 899 s | WARNING | nada |
| R01 | fuera de rango 900 s | WARNING | ESCALAR CRITICAL |
| R01 | en rango 2 lecturas (`in_range_n` = 2) | WARNING | nada |
| R01 | en rango 3 lecturas | WARNING | RESOLVER |
| R01 | fuera de rango 600 s pero `silence_s` = 181 | — | nada (dato obsoleto) |
| R02 | `rate_n` = 2 | — | nada |
| R02 | `rate_n` = 3 | — | ABRIR INFO |
| R02 | `rate_n` = 1 | INFO | nada |
| R02 | `rate_n` = 0 | INFO | RESOLVER |
| R03 | `silence_s` = 180,0 | — | nada |
| R03 | `silence_s` = 180,1 | — | ABRIR WARNING |
| R03 | `silence_s` = 600,0 | — | ABRIR WARNING |
| R03 | `silence_s` = 600,1 | — | ABRIR CRITICAL |
| R03 | `silence_s` = 700 | WARNING | ESCALAR CRITICAL |
| R03 | `silence_s` = 200 | CRITICAL | nada |
| R03 | fresco, `since_gap_n` = 1 | CRITICAL | nada |
| R03 | fresco, `since_gap_n` = 2 | CRITICAL | RESOLVER |
| R04 | batería 20,0 | — | nada |
| R04 | batería 19,9 | — | ABRIR WARNING |
| R04 | batería 10,0 | — | ABRIR WARNING |
| R04 | batería 9,9 | — | ABRIR CRITICAL |
| R04 | batería 9,9 | WARNING | ESCALAR CRITICAL |
| R04 | batería 25 | WARNING | nada (histéresis) |
| R04 | batería 29,9 | WARNING | nada |
| R04 | batería 30,0 | WARNING | RESOLVER |
| R05 | respaldo 599 s | — | nada |
| R05 | respaldo 600 s | — | ABRIR WARNING |
| R05 | respaldo 3599 s | WARNING | nada |
| R05 | respaldo 3600 s | WARNING | ESCALAR CRITICAL |
| R05 | `no_backup_n` = 1 | WARNING | nada |
| R05 | `no_backup_n` = 2 | WARNING | RESOLVER |
| R06 | `n5` = 4, media −110 | — | nada |
| R06 | media −100,0 | — | nada |
| R06 | media −100,2 | — | ABRIR INFO |
| R06 | media −97 | INFO | nada (histéresis) |
| R06 | media −95,0 | INFO | nada |
| R06 | media −94,8 | INFO | RESOLVER |

## 6. Ciclo de vida y persistencia (`store.py`)

Rol `alert_engine`: `SELECT` en `sites`, `devices`, `readings`, `device_status`; `SELECT, INSERT, UPDATE` en `alerts`. **No se cambian permisos ni esquema.** Todo parametrizado.

```mermaid
stateDiagram-v2
    [*] --> OPEN: la condición cumple el umbral
    OPEN --> OPEN: sube la severidad (se avisa otra vez)
    OPEN --> ACKNOWLEDGED: ACK por API
    ACKNOWLEDGED --> OPEN: sube la severidad (el ACK se anula)
    OPEN --> RESOLVED: se cumple la condición de resolución
    ACKNOWLEDGED --> RESOLVED: se cumple la condición de resolución
    RESOLVED --> [*]
```

```sql
-- Abrir (idempotente). El índice único parcial impide una segunda alerta activa.
INSERT INTO alerts (device_id, rule_id, severity, state, opened_at, context)
VALUES (%s, %s, %s::alert_severity, 'OPEN', %s, %s::jsonb)
ON CONFLICT (device_id, rule_id) WHERE state <> 'RESOLVED' DO NOTHING
RETURNING alert_id;

-- Escalar: la severidad sube; si había ACK, se anula y vuelve a OPEN.
UPDATE alerts SET severity = %s::alert_severity, state = 'OPEN', acked_at = NULL,
       context = context || %s::jsonb
WHERE alert_id = %s AND state <> 'RESOLVED';

-- Resolver.
UPDATE alerts SET state = 'RESOLVED', resolved_at = %s
WHERE alert_id = %s AND state <> 'RESOLVED';

-- Alertas activas (se leen una vez por tick).
SELECT alert_id, device_id, rule_id, severity::text, state::text, opened_at, acked_at,
       last_notified_at, context
FROM alerts WHERE state <> 'RESOLVED';

-- ¿Hubo R02 reciente? (causa probable de R01)
SELECT EXISTS (SELECT 1 FROM alerts
               WHERE device_id = %s AND rule_id = 'R02' AND opened_at >= %s);

-- Candado: una sola instancia evalúa a la vez. Se libera al terminar la transacción.
SELECT pg_try_advisory_xact_lock(%s);
```

- `opened_at` y `resolved_at` salen del reloj inyectado (`now`), no de `now()` de la base de datos. Así la prueba de 24 h simuladas produce horas coherentes.
- Los CHECK de la tabla se cumplen: `RESOLVED` lleva `resolved_at`; `ACKNOWLEDGED` lleva `acked_at` (lo escribe la API en 4E).
- El ACK que llegue entre la lectura de alertas activas y la escritura no causa daño: `escalar` lo anula a propósito y `resolver` convive con él.
- Contexto de la alerta (`alerts.context`, jsonb): `site_id`, `site_name`, `device_label`, `storage_class`, `temp_c`, `min_c`, `max_c`, `rssi_dbm`, `battery_pct`, `on_backup_power`, `last_seen` (ISO UTC), y según la regla `minutes_out_of_range` (R01), `silence_s` (R03), `minutes_on_backup` (R05), `rssi_avg5` (R06), `probable_cause` (R01). Se escribe al abrir y se refresca al escalar. Nunca incluye secretos ni payloads.

## 7. Avisos (`notify.py`)

### 7.1 Qué se avisa y cuándo

Solo las reglas de `notifications.notifiable_rules` (R01, R03, R04, R05). `pending_notifications(alertas, now, cfg)` es una función pura:

| Tipo | Condición |
|---|---|
| `opened` | Alerta activa y sin `context.notified_severity` |
| `escalated` | Alerta activa con severidad mayor que `context.notified_severity` |
| `reminder` | Alerta activa CRITICAL en estado `OPEN` (sin ACK) con `now − last_notified_at ≥ reminder_every_s` (1800) |
| `resolved` | Alerta `RESOLVED` con `notified_severity` presente, sin `resolved_notified`, y `resolved_at` dentro de `resolved_window_s` |

Una alerta resuelta que nunca llegó a avisarse no genera aviso. Un ACK (`state = ACKNOWLEDGED`) detiene los recordatorios; no cierra la alerta.

Tras un envío correcto, el motor anota en la base de datos: `last_notified_at = now` y `context.notified_severity = severidad` (o `context.resolved_notified = true` para `resolved`). Si el envío falla (`NotifyError`), no anota nada y no vuelve a intentarlo hasta pasados 60 s (`now`), una espera por aviso guardada en memoria; si el proceso reinicia, reintenta de inmediato.

### 7.2 Interfaz

```python
class Notifier(Protocol):
    def send(self, notification: Notification) -> None:   # lanza NotifyError si falla
```

- `LogNotifier`: escribe el aviso como un evento JSON `notification_sent` con el texto. Es el canal por defecto (`NOTIFIER=log`): el sistema funciona sin cuenta de Telegram.
- `TelegramNotifier(token, chat_id, timeout_s, client=None)`: `POST https://api.telegram.org/bot<token>/sendMessage` con JSON `{"chat_id": ..., "text": ..., "disable_web_page_preview": true}`, sin `parse_mode` (texto plano: un nombre con `_` o `*` no rompe el mensaje). Correcto solo con HTTP 200 y `"ok": true`. Cualquier otro caso (estado ≠ 200, `ok` falso, tiempo agotado, error de red) lanza `NotifyError("telegram_http_<estado>")` o `NotifyError("telegram_<TipoDeExcepción>")`. **El mensaje del error nunca incluye la URL** (lleva el token) ni el cuerpo de la respuesta.

### 7.3 Formato del mensaje (texto plano, español)

```
[CRITICAL] ABIERTA · R01 TEMP_EXCURSION
Hospital A (sintético) · Nevera vacunas 2 (SIM-HA-002)
Temperatura 12.3 °C (rango 2.0 a 8.0 °C). Fuera de rango desde hace 17 min.
Señal -78 dBm · Batería 100 % · Respaldo: no · Último dato: 2026-01-01T05:17:05Z
Posible causa: puerta abierta o carga reciente.
```

- Primera línea: `[SEVERIDAD] TIPO · ID NOMBRE`, con TIPO en `ABIERTA`, `ESCALADA`, `RECORDATORIO` o `RESUELTA`.
- Línea de detalle según la regla: R01 como arriba; R03 `Sin datos desde hace N min.`; R04 `Batería N %.`; R05 `Con batería de respaldo desde hace N min.`; R02 y R06 un texto genérico (no se avisan, pero la función debe soportarlos).
- `RESUELTA` sustituye la línea de detalle por `Resuelta tras N min.` (N = `resolved_at − opened_at`).
- `RECORDATORIO` añade `Sin ACK desde hace N min.`
- Contiene siempre sitio, dispositivo, temperatura, rango, minutos fuera de rango (R01), `rssi_dbm`, `battery_pct`, `on_backup_power` y `last_seen`, como exige `alert-rules.md` (sección 3).

## 8. Configuración

`config/storage_classes.yaml` (comentado, sección «Parámetros») y variables de entorno:

| Variable | Obligatoria | Por defecto | Notas |
|---|---|---|---|
| `DB_HOST` | no | `localhost` | |
| `DB_PORT` | no | `5432` | 1–65535 |
| `POSTGRES_DB` | **sí** | — | |
| `ALERT_ENGINE_DB_PASSWORD` | **sí** | — | usuario fijo `alert_engine`; nunca se registra |
| `TICK_S` | no | `15` | entero entre 5 y 60 |
| `RULES_FILE` | no | `config/storage_classes.yaml` | en el contenedor `/app/config/storage_classes.yaml` |
| `NOTIFIER` | no | `log` | `log` o `telegram` |
| `TELEGRAM_BOT_TOKEN` | si `NOTIFIER=telegram` | — | nunca se registra ni aparece en errores |
| `TELEGRAM_CHAT_ID` | si `NOTIFIER=telegram` | — | |
| `TELEGRAM_TIMEOUT_S` | no | `5` | entre 1 y 30 |
| `LOG_LEVEL` | no | `INFO` | |
| `HEARTBEAT_PATH` | no | `/tmp/alert-engine.alive` | |

Validación del YAML (error `ConfigError` que nombra la clave, nunca un valor secreto): claves obligatorias presentes; números positivos; `warning_after_s` < `critical_after_s` (R01, R05); `critical_below_pct` < `warning_below_pct` < `resolve_at_pct` (R04); `open_below_dbm` < `resolve_above_dbm` (R06); `stale_after_s` ≥ `period_s`; las tres clases presentes con `min_c` < `max_c`.

## 9. Seguridad

| Riesgo | Control |
|---|---|
| Token de Telegram filtrado (amenaza 6 de `threat-model.md`) | Solo en `.env` y en el entorno del contenedor. Nunca en logs, contexto de alertas, mensajes de error ni la salida de `docker compose config` pegada en público. `repr=False` en `Settings`. Errores del notificador sin URL |
| Inyección SQL (amenaza 10) | Consultas parametrizadas, regla `S608` de ruff; `facts.sql` es un archivo fijo con parámetros con nombre |
| Rol con demasiados permisos | `alert_engine` solo escribe en `alerts`. Una prueba de integración comprueba que no puede insertar lecturas ni borrar alertas |
| Doble instancia | Candado consultivo por transacción: la segunda instancia omite el tick |
| Contenedor | Usuario no root (uid 10001), `read_only`, `cap_drop: ALL`, `no-new-privileges`, `tmpfs /tmp`, `config/` montado en solo lectura |
| Notificación suplantada o spam | El mensaje solo sale del motor al `chat_id` configurado; un dispositivo no controla el texto (solo valores numéricos del contexto y el nombre de `devices`) |
| Telegram caído | La alerta queda en `alerts` y en Grafana; el aviso se reintenta cada 60 s |

## 10. Observabilidad

Logs JSON (una línea por evento, mismas reglas que el ingestor): `started`, `alert_opened`, `alert_escalated`, `alert_resolved` (con `device_id`, `rule_id`, `severity`), `notification_sent`, `notification_failed` (con `error` = código sin URL), `lock_busy`, `tick_failed` (con `error`), `stats` cada 15 min (ticks, alertas abiertas, avisos enviados y fallidos), `stopped`. Un tick sin cambios no escribe nada.

Salud: el motor escribe el latido `/tmp/alert-engine.alive` tras cada tick sin error y `python -m alert_engine.health` sale con 0 si el latido tiene ≤ 60 s (4 ticks). Si la base de datos falla, el tick registra `tick_failed`, el latido envejece y Docker marca el contenedor `unhealthy`.

Consulta rápida: `scripts/list_alerts.py` muestra las alertas abiertas y las últimas resueltas (solo lectura, rol `grafana_ro`).

## 11. Pruebas de aceptación

| # | Prueba | Tipo | Criterio |
|---|---|---|---|
| 1 | Decisión de las 6 reglas (sección 5.1: 38 casos) y `evaluate_device` | unitaria | Todos en verde |
| 2 | Configuración (valores por defecto, obligatorias, límites, `repr` sin secretos) y validación del YAML | unitaria | Todos en verde |
| 3 | Consistencia del YAML con `infra/timescaledb/init/003_seed.sql` (rango por clase) | unitaria | Coinciden |
| 4 | Avisos pendientes: `opened`, `escalated`, `reminder` (a 1800 s, no antes, no con ACK, solo CRITICAL), `resolved`, resuelta sin aviso previo, resuelta caducada | unitaria | Todos en verde |
| 5 | Formato del mensaje: contiene sitio, dispositivo, temperatura, rango, minutos, señal, batería, respaldo y `last_seen`; `probable_cause` | unitaria | Todos en verde |
| 6 | `TelegramNotifier` con `MockTransport`: éxito; HTTP 400; `ok` falso; tiempo agotado; **el token no aparece en la excepción ni en el log** | unitaria | Todos en verde |
| 7 | Motor con almacén falso: abre, escala, resuelve; `probable_cause`; ACK → escalar → `OPEN`; datos obsoletos mantienen estado | unitaria | Todos en verde |
| 8 | Reinicio: una instancia nueva sobre el mismo estado no duplica alertas ni repite avisos | unitaria | 0 duplicados |
| 9 | Fallo del notificador: la alerta existe, reintento a los 60 s simulados, sin avisos duplicados al recuperarse | unitaria | Todos en verde |
| 10 | Candado ocupado: el tick se omite sin escribir | unitaria | Todos en verde |
| 11 | Bucle con reloj y `sleep` falsos: cadencia de 15 s, un error de BD no detiene el bucle, `stop_event` termina | unitaria | Todos en verde |
| 12 | Evaluador: recall, precisión y falsos positivos sobre un caso mínimo | unitaria | Todos en verde |
| 13 | Hechos SQL por regla sobre datos sembrados: positivo, negativo e histéresis; visibilidad por `received_at`; `ts` futuro ≤ y > 300 s; hueco; dispositivo sin lecturas | integración | Todos en verde |
| 14 | El rol `alert_engine` no puede `INSERT` en `readings` ni `DELETE` en `alerts` | integración | `InsufficientPrivilege` |
| 15 | Escenario de 24 h (`validation_24h`, 5761 ticks de 15 s) | integración | **Recall 100 %, precisión ≥ 90 %**, 0 alertas R01 durante aperturas de puerta benignas |
| 16 | Latencia: toda alerta notificable se abre ≤ 30 s después de la condición (oráculo independiente sobre los datos crudos) | integración | máx. ≤ 30 s |
| 17 | Reinicio durante las 24 h (motor reemplazado cada 120 min simulados) | integración | Mismo recall; 0 pares `(alert_id, tipo)` repetidos salvo `reminder` |
| 18 | Cobertura de `alert_engine` con pruebas unitarias | unitaria | ≥ 70 % |

Definiciones de validación (de `alert-rules.md`, sección 5, precisadas):

- **Recall:** fallos `real_fault` del ground truth con al menos una alerta de sus `expected_rules` abierta dentro de su ventana `[start_ts, window_end_ts]`, entre 10.
- **Precisión:** alertas notificables (R01, R03, R04, R05) que caen en la ventana de un `real_fault` del mismo dispositivo con una regla de `expected_rules` o `allowed_rules`, entre todas las notificables abiertas.
- **R02 en aperturas benignas** se informa como diagnóstico (no entra en recall ni en precisión).
- En la prueba las lecturas se insertan con `received_at = ts + 1 s` (latencia de ingestión típica medida en 4C: p95 < 2 s).

## 12. Resultados del prototipo de referencia

Antes de pasar el diseño a código se comprobó con un prototipo (no incluido en el repositorio) que usa el mismo `facts.sql` y las mismas reglas, sobre PostgreSQL 16 con el escenario `validation_24h` (semilla 42) y 5761 ticks de 15 s:

| Medida | Resultado |
|---|---|
| Recall | **10 / 10** |
| Precisión (alertas notificables en ventana de fallo) | **14 / 14** |
| Falsos positivos | 0; ninguna de las 30 aperturas de puerta benignas abrió R01 |
| Latencia de apertura (oráculo sobre datos crudos) | máx. 15 s (un tick) |
| R02 en aperturas benignas | 18 / 30 con 3 lecturas (26 / 30 con 2 lecturas) |
| Alertas totales | 34: 14 notificables (7 R01, 2 R03, 3 R04, 2 R05) y 20 R02; 3 abiertas al final (los 3 `compressor_failure`, que duran hasta el final) |
| Reproducción de 24 h | 74–83 s (≈ 14 ms por tick) |

Primera alerta notificable por fallo (minutos tras el inicio del fallo):

| Fallo | Dispositivo | Alertas |
|---|---|---|
| `power_outage` | SIM-FB-001 | R05 +10,5; R01 +62,5; R04 +100,5 |
| `door_left_open` | SIM-HA-002 | R01 +10,2 |
| `compressor_failure` | SIM-HA-001 | R01 +75,2 |
| `node_offline` | SIM-HA-003 | R03 +2,2 |
| `low_battery` | SIM-FB-003 | R04 +61,8 |
| `compressor_failure` | SIM-FB-004 | R01 +62,8 |
| `door_left_open` | SIM-FB-002 | R01 +8,5 |
| `power_outage` | SIM-HA-004 | R05 +10,5; R01 +60,5; R04 +100,5 |
| `compressor_failure` | SIM-LC-001 | R01 +45,8 |
| `node_offline` | SIM-LC-002 | R03 +3,0 |

También se probó el escenario `demo` (R06 se abre en `weak_signal` y se resuelve al terminar; `probable_cause` presente en el R01 de `door_left_open`) y el rol `alert_engine`: puede insertar en `alerts` con la columna de identidad y con `ON CONFLICT`.

Esto valida el diseño, no el motor real, que se mide en la Fase 4D con `tests/integration/alert_engine` y TimescaleDB 2.32.

## 13. Límites y riesgos

- **Sin lecturas, sin alerta.** Un dispositivo que nunca envió una lectura visible no genera R03. Si el sistema arranca sin datos no hay avalancha de avisos, pero un dispositivo nunca visto tampoco se detecta.
- **`sensor_drift` no se detecta** (limitación declarada de la v1; la cubre `analytics` en parte).
- **R02 cubre el 60 % de las aperturas breves** (18 de 30): una apertura de 90–105 s produce solo 2 pasos rápidos. Es una alerta de contexto, no de aviso; el parámetro `min_fast_readings` permite pasar a 2 (26 de 30) a costa de más ruido.
- **Reloj de la base de datos.** El silencio usa `received_at` (`now()` del servidor) y el motor usa su propio reloj: deben estar sincronizados. Con Docker Desktop un desfase de segundos desplaza R03; `scripts/pipeline_health.py` ya lo mide.
- **Duración máxima medida de una racha: 6 h** (ventana). No afecta a ninguna severidad.
- **Un solo motor activo.** El candado consultivo lo garantiza; no hay balanceo de carga.
- **Aviso al menos una vez.** Una caída justo entre enviar y anotar produce un aviso repetido.
- **Sin degradación de severidad.** Una alerta CRITICAL permanece CRITICAL hasta resolverse.
- **SQL validado en PostgreSQL 16 sin TimescaleDB.** Las funciones usadas (ventanas, `FILTER`, `LATERAL`) son estándar; las pruebas de integración 13 a 17 lo confirman sobre TimescaleDB 2.32 en 4D.
- **Telegram:** requiere salida a Internet desde el contenedor y un bot propio; sin ellos el sistema usa `LogNotifier`.
