-- Hechos por dispositivo en el instante :now. Una sola consulta por tick, solo lectura.
-- Validada en PostgreSQL 16 con el escenario de 24 h (docs/alert-engine-design.md, sección 4).
--
-- Parámetros con nombre (psycopg):
--   now            timestamptz         instante de evaluación (reloj inyectable)
--   lookback_s     double precision    ventana de lecturas, en segundos (lookback_min * 60)
--   max_future_s   double precision    ts futuro tolerado (mismo límite que el ingestor: 300)
--   stale_s        double precision    3 x periodo; separa "dato fresco" de "silencio"
--   cls, rate      text[], float8[]    max_rate_c_per_min por clase de almacenamiento
--
-- Regla de visibilidad: una lectura existe para el motor cuando received_at <= now.
-- Con ts se miden duraciones (el desfase del reloj del dispositivo se cancela);
-- con received_at se mide el silencio (reloj del servidor).
WITH cp AS (
    SELECT c AS storage_class, r AS max_rate
    FROM unnest(%(cls)s::text[], %(rate)s::float8[]) AS t (c, r)
),
win AS (
    SELECT r.device_id, r.ts, r.temp_c, r.battery_pct, r.rssi_dbm, r.on_backup_power,
           (r.temp_c < d.min_c OR r.temp_c > d.max_c) AS oor,
           extract(epoch FROM r.ts - lag(r.ts) OVER w) AS dt_s,
           abs(r.temp_c - lag(r.temp_c) OVER w) AS dtemp,
           avg(r.rssi_dbm) OVER (w ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) AS rssi_avg5,
           count(*) OVER (w ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) AS n5,
           cp.max_rate
    FROM readings r
    JOIN devices d USING (device_id)
    JOIN cp ON cp.storage_class = d.storage_class::text
    WHERE r.ts > %(now)s - make_interval(secs => %(lookback_s)s)
      AND r.ts <= %(now)s + make_interval(secs => %(max_future_s)s)
      AND r.received_at <= %(now)s
    WINDOW w AS (PARTITION BY r.device_id ORDER BY r.ts)
),
st AS (
    SELECT w.*,
           (w.dt_s IS NOT NULL AND w.dt_s <= %(stale_s)s
            AND w.dtemp / (w.dt_s / 60.0) > w.max_rate) AS fast
    FROM win w
),
agg AS (
    SELECT device_id,
           max(ts) AS latest_ts,
           max(ts) FILTER (WHERE NOT oor) AS last_in,
           max(ts) FILTER (WHERE oor) AS last_oor,
           max(ts) FILTER (WHERE NOT on_backup_power) AS last_nobk,
           max(ts) FILTER (WHERE on_backup_power) AS last_bk,
           max(ts) FILTER (WHERE NOT fast) AS last_notfast,
           max(ts) FILTER (WHERE dt_s > %(stale_s)s) AS last_gap_ts
    FROM st
    GROUP BY device_id
),
g AS (
    SELECT s.device_id,
           min(s.ts) FILTER (WHERE s.oor AND s.ts > coalesce(a.last_in, '-infinity')) AS oor_since,
           count(*) FILTER (WHERE NOT s.oor AND s.ts > coalesce(a.last_oor, '-infinity')) AS in_range_n,
           count(*) FILTER (WHERE s.fast AND s.ts > coalesce(a.last_notfast, '-infinity')) AS rate_n,
           count(*) FILTER (WHERE s.ts >= coalesce(a.last_gap_ts, '-infinity')) AS since_gap_n,
           min(s.ts) FILTER (WHERE s.on_backup_power
                             AND s.ts > coalesce(a.last_nobk, '-infinity')) AS backup_since,
           count(*) FILTER (WHERE NOT s.on_backup_power
                            AND s.ts > coalesce(a.last_bk, '-infinity')) AS no_backup_n,
           max(s.rssi_avg5) FILTER (WHERE s.ts = a.latest_ts) AS rssi_avg5,
           max(s.n5) FILTER (WHERE s.ts = a.latest_ts) AS n5
    FROM st s
    JOIN agg a ON a.device_id = s.device_id
    GROUP BY s.device_id
)
SELECT d.device_id, d.site_id, si.name AS site_name, d.label,
       d.storage_class::text AS storage_class,
       d.min_c::float8 AS min_c, d.max_c::float8 AS max_c,
       l.ts AS latest_ts, l.received_at AS latest_received_at,
       l.temp_c, l.battery_pct::float8 AS battery_pct, l.rssi_dbm, l.on_backup_power,
       extract(epoch FROM %(now)s::timestamptz - l.received_at) AS silence_s,
       g.oor_since,
       coalesce(g.in_range_n, 0) AS in_range_n,
       coalesce(g.rate_n, 0) AS rate_n,
       coalesce(g.since_gap_n, 0) AS since_gap_n,
       g.backup_since,
       coalesce(g.no_backup_n, 0) AS no_backup_n,
       g.rssi_avg5,
       coalesce(g.n5, 0) AS n5
FROM devices d
JOIN sites si ON si.site_id = d.site_id
JOIN LATERAL (
    SELECT r.ts, r.received_at, r.temp_c, r.battery_pct, r.rssi_dbm, r.on_backup_power
    FROM readings r
    WHERE r.device_id = d.device_id
      AND r.ts <= %(now)s + make_interval(secs => %(max_future_s)s)
      AND r.received_at <= %(now)s
    ORDER BY r.ts DESC
    LIMIT 1
) l ON true
LEFT JOIN g ON g.device_id = d.device_id
ORDER BY d.device_id;
