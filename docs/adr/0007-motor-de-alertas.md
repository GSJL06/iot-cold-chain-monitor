# ADR 0007 — Motor de alertas: hechos en SQL, decisión en Python puro y estado en la base de datos

| | |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-11-27 |
| Relacionada | ADR 0001, ADR 0004, ADR 0006, `docs/alert-engine-design.md`, `docs/alert-rules.md` |

## Contexto

La Fase 4D exige reglas R01–R06 con histéresis, una alerta abierta por dispositivo y regla, reinicio sin pérdida ni duplicados, alerta abierta ≤ 30 s tras la condición, recall del 100 % y precisión ≥ 90 % en 24 h simuladas, y cobertura ≥ 70 % en un CI que no tiene base de datos.

El ADR 0001 ya fijó que el motor lee la base de datos y no el flujo MQTT. Quedaban por decidir dónde viven las reglas, cómo se mide el tiempo y cómo se evita avisar dos veces.

## Decisión

1. **Hechos en SQL, decisión en Python puro.** Una consulta (`facts.sql`) calcula por dispositivo rachas, silencios y medias móviles. Las reglas son funciones puras de esos hechos (`rules.decide`). Se prueban sin base de datos y sus umbrales salen del YAML.
2. **El estado es la base de datos.** El motor solo guarda en memoria la espera de reintento de avisos. Reiniciar no pierde ni duplica alertas: el índice único parcial lo garantiza y `INSERT ... ON CONFLICT DO NOTHING` lo hace idempotente.
3. **Relojes.** Visibilidad y silencio con `received_at` (reloj del servidor); duraciones con `ts` (el desfase del dispositivo se cancela). Evita un R03 falso por un dispositivo con el reloj adelantado o atrasado hasta el límite de 300 s que ya admite el ingestor.
4. **Reloj inyectable.** `tick(now)` recibe la hora; `opened_at` y `resolved_at` salen de ella. Una prueba reproduce 24 h en ~80 s.
5. **Una consulta de hechos por tick**, con ventana de 6 h. Medido en el prototipo: ≈ 14 ms por tick (una ventana de 24 h con subconsultas tardaba 68 ms).
6. **Datos obsoletos no opinan.** Con el último dato recibido hace más de 180 s, R01, R02, R04, R05 y R06 mantienen su estado. Solo R03 actúa. Evita alertas con información vieja tras una parada.
7. **La severidad solo sube.** Si sube tras un ACK, la alerta vuelve a `OPEN` y se avisa de nuevo.
8. **Avisos fuera de la transacción, al menos una vez.** Primero se confirma la alerta; después se envía el aviso; después se anota (`last_notified_at` y `context.notified_severity`). Un fallo del canal no pierde la alerta y se reintenta cada 60 s.
9. **Candado consultivo** (`pg_try_advisory_xact_lock`) por tick: una segunda instancia omite el tick. No hay balanceo de carga.
10. **Rango por dispositivo desde `devices`**; el YAML aporta `max_rate_c_per_min` y las reglas. Los `min_c` y `max_c` del YAML se conservan como referencia y una prueba comprueba que coinciden con `003_seed.sql`.
11. **Telegram en texto plano**, sin `parse_mode`. El token nunca se registra y los errores del notificador no incluyen la URL (que lo contiene). Canal por defecto: `LogNotifier`.
12. **R02 = 3 lecturas consecutivas** con variación superior al límite. Cubre 18 de 30 aperturas de puerta benignas (26 de 30 con 2 lecturas); es contexto, no aviso.
13. **Sin cambios de esquema ni de permisos.** El motor usa las tablas y los privilegios de 4A.

## Alternativas descartadas

| Alternativa | Por qué no |
|---|---|
| Reglas completas en SQL (disparadores, `pg_cron`) | Umbrales y histéresis en SQL no se prueban sin base de datos y el CI no tiene una; la cobertura exigida sería inalcanzable |
| Reglas completas en Python sobre el flujo MQTT | Pierde el estado de las ventanas al reiniciar (ADR 0001) |
| Evaluar con `ts <= now` y silencio con `ts` | Un reloj de dispositivo atrasado 4 min produce R03 permanente; adelantado, oculta lecturas |
| APScheduler o Celery | Infraestructura sin necesidad: un bucle de 15 s basta |
| Tabla `notifications` aparte | Exigiría cambiar el esquema y el volumen de 4A; `context` y `last_notified_at` bastan |
| Avisar dentro de la transacción | Mantendría una conexión abierta mientras se espera a Telegram y una caída del canal desharía alertas ya detectadas |

## Consecuencias

- Todo umbral está en `config/storage_classes.yaml`: cambiarlo exige repetir la prueba de escenario de 24 h.
- El motor depende de que el reloj del servidor y el de la base de datos estén sincronizados (desfase en segundos desplaza R03).
- Los dispositivos que nunca enviaron una lectura no generan R03.
- La v1 no detecta `sensor_drift`.

## Verificación (pendiente hasta el cierre de 4D)

- Prototipo sobre PostgreSQL 16 con `validation_24h`: recall 10/10, precisión 14/14, latencia máxima 15 s.
- Pendiente de medir con el motor real sobre TimescaleDB 2.32: pruebas de integración 13 a 17 de `docs/alert-engine-design.md` y salida en `docs/evidence/4d-alert-engine.txt`.
