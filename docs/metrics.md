# Métricas medidas — ColdChain Monitor

Valores medidos de los objetivos de `docs/architecture.md` (sección 9). Cada fila indica el comando que lo reproduce y dónde queda la evidencia. Los datos son sintéticos.

Estado: primera versión (Fase 4D). Se completa en la Fase 4F.

| # | Objetivo | Valor medido | Comando de reproducción | Evidencia | Fase |
|---|---|---|---|---|---|
| 1 | Stack arriba en ≤ 3 min desde un clon limpio | pendiente | cronómetro desde `git clone` hasta el dashboard con datos | — | 4F |
| 2 | p95 publicación → fila < 2 s a 20 msg/s | 0,257 s (1200 de 1200 mensajes, 0 perdidos) | `python scripts/load_test.py --rate 20 --seconds 60` | `docs/evidence/4c-ingestor.txt` | 4C |
| 3 | 0 huecos de `seq` en 1 h | 0 huecos en una ventana de 5 min con el ingestor parado 45 s; la medición de 1 h queda pendiente | `python scripts/pipeline_health.py --minutes 60` | `docs/evidence/4c-ingestor.txt` | 4F |
| 4 | Alerta abierta ≤ 30 s después de cumplirse la condición | <<LATENCIA_MAX_S>> s de latencia máxima en las alertas notificables de 24 h simuladas | `pytest -m integration tests/integration/alert_engine/test_ae_scenario_24h.py -s` | `docs/evidence/4d-alert-engine.txt` | 4D |
| 5 | Recall 100 % y precisión ≥ 90 % en 24 h simuladas | recall <<RECALL>>, precisión <<PRECISION>> | el mismo comando de la fila 4 | `docs/evidence/4d-alert-engine.txt` | 4D |
| 6 | Cobertura ≥ 70 % en `alert-engine` y CI verde | <<COBERTURA>> % de cobertura; CI en verde | `pytest tests/unit/alert_engine -q --cov=services/alert-engine/src/alert_engine --cov-report=term-missing` | `docs/evidence/4d-alert-engine.txt` | 4D |

## Notas de medición

- Filas 4 y 5: escenario `config/scenarios/validation_24h.yaml` (semilla 42, 12 dispositivos, 10 fallos reales y 30 aperturas de puerta benignas), 5761 evaluaciones de 15 s con reloj simulado sobre TimescaleDB 2.32. Las lecturas se insertan con `received_at = ts + 1 s`; la latencia de ingestión real se mide en la fila 2.
- Fila 4: la latencia se mide contra un oráculo independiente que recorre los datos crudos y calcula el primer instante en que se cumple cada condición.
- Definiciones de recall y precisión: `docs/alert-rules.md`, sección 5, y `docs/alert-engine-design.md`, sección 11.
- Fila 2: la latencia de la prueba de reinicio del ingestor (33 s de p95 en ese tramo) incluye el atraso acumulado mientras estuvo parado; no es una medida de régimen.
