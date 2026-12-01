WITH report AS (
    SELECT %(as_of)s::timestamptz AS as_of, %(bucket_width)s::interval AS bucket_width,
           date_trunc('minute', %(as_of)s::timestamptz, 'UTC') AS window_end
),
bounds AS (
    SELECT s.id, s.kind, s.active_from, s.retired_at, r.as_of, r.bucket_width, r.window_end,
           r.window_end - %(span)s::interval AS window_start,
           make_interval(secs => s.period_s) AS cadence,
           TIMESTAMPTZ '1970-01-01 00:00:00+00' AS epoch
    FROM public.services s CROSS JOIN report r
    WHERE s.id = %(service_id)s
),
expected AS (
    SELECT tick.slot_at
    FROM bounds b
    CROSS JOIN LATERAL generate_series(
        date_bin(b.cadence, GREATEST(b.window_start, b.active_from), b.epoch),
        LEAST(b.window_end, COALESCE(b.retired_at, b.window_end)),
        b.cadence
    ) tick(slot_at)
    WHERE tick.slot_at >= GREATEST(b.window_start, b.active_from)
      AND tick.slot_at < LEAST(b.window_end, COALESCE(b.retired_at, b.window_end))
),
samples AS (
    SELECT c.*
    FROM bounds b CROSS JOIN expected e
    JOIN public.checks c ON c.slot_at = e.slot_at
    WHERE c.service_id = b.id AND c.observed_at <= b.as_of
),
counts AS (
    SELECT (SELECT count(*) FROM expected) AS expected, count(*) AS recorded,
           count(*) FILTER (WHERE state = 'UP') AS up,
           count(*) FILTER (WHERE state = 'DOWN') AS down,
           count(*) FILTER (WHERE state = 'UNKNOWN') AS unknown
    FROM samples
),
prior_known AS (
    SELECT c.slot_at, c.observed_at, c.state
    FROM bounds b JOIN public.checks c ON c.service_id = b.id
    WHERE c.slot_at >= b.active_from AND c.slot_at < b.window_start
      AND (b.retired_at IS NULL OR c.slot_at < b.retired_at)
      AND c.observed_at <= b.as_of
      AND c.slot_at = date_bin(b.cadence, c.slot_at, b.epoch)
      AND c.state IN ('UP', 'DOWN')
    ORDER BY c.slot_at DESC LIMIT 1
),
known AS (
    SELECT slot_at, observed_at, state FROM prior_known
    UNION ALL
    SELECT slot_at, observed_at, state FROM samples WHERE state IN ('UP', 'DOWN')
),
transitions AS (
    SELECT slot_at, observed_at, state,
           lag(state) OVER (ORDER BY slot_at) AS previous_state,
           lag(slot_at) OVER (ORDER BY slot_at) AS previous_slot_at
    FROM known
),
events AS (
    SELECT t.slot_at, t.observed_at,
           CASE t.state WHEN 'DOWN' THEN 'failure' ELSE 'recovery' END AS type,
           t.previous_state, t.previous_slot_at,
           COALESCE(t.slot_at - t.previous_slot_at > b.cadence, false) AS gap
    FROM transitions t CROSS JOIN bounds b
    WHERE t.slot_at >= b.window_start
      AND (
          (t.state = 'DOWN' AND t.previous_state IS DISTINCT FROM 'DOWN')
          OR (t.state = 'UP' AND t.previous_state = 'DOWN')
      )
),
latency AS (
    SELECT date_bin(b.bucket_width, c.slot_at, b.window_start) AS bucket_start,
           count(*) AS sample_count, avg(c.http_ms) AS mean_http_ms
    FROM samples c CROSS JOIN bounds b
    WHERE b.kind IN ('http', 'https') AND c.state = 'UP'
      AND c.http_stage_status = 'ok' AND c.http_status BETWEEN 200 AND 299 AND c.http_ms IS NOT NULL
    GROUP BY 1
),
buckets AS (
    SELECT tick.bucket_start, COALESCE(l.sample_count, 0) AS sample_count, l.mean_http_ms
    FROM bounds b
    CROSS JOIN LATERAL generate_series(
        b.window_start, b.window_end - b.bucket_width, b.bucket_width
    ) tick(bucket_start)
    LEFT JOIN latency l ON l.bucket_start = tick.bucket_start
),
observed_checks AS NOT MATERIALIZED (
    SELECT c.*
    FROM bounds b JOIN public.checks c ON c.service_id = b.id
    WHERE c.slot_at BETWEEN b.active_from AND b.as_of
      AND (b.retired_at IS NULL OR c.slot_at < b.retired_at)
      AND c.observed_at <= b.as_of
      AND c.slot_at = date_bin(b.cadence, c.slot_at, b.epoch)
),
latest AS (
    SELECT * FROM observed_checks ORDER BY slot_at DESC LIMIT 1
)
SELECT jsonb_build_object(
    'as_of', b.as_of, 'window', %(window)s::text,
    'window_start', b.window_start, 'window_end', b.window_end,
    'service', to_jsonb(s), 'latest', to_jsonb(l),
    'last_verified_tls', (
        SELECT to_jsonb(tls) FROM (
            SELECT observed_at AS verified_at, tls_expires_at AS expires_at
            FROM observed_checks
            WHERE b.kind = 'https' AND tls_status = 'ok' AND tls_expires_at IS NOT NULL
            ORDER BY slot_at DESC LIMIT 1
        ) tls
    ),
    'current_status', CASE
        WHEN l.state IS NULL THEN 'NO DATA'
        WHEN b.as_of - l.observed_at > 2 * b.cadence THEN 'STALE'
        ELSE l.state
    END,
    'summary', jsonb_build_object(
        'expected', c.expected, 'recorded', c.recorded,
        'up', c.up, 'down', c.down, 'known', c.up + c.down,
        'unknown', c.unknown, 'missing', c.expected - c.recorded,
        'observed_availability_pct', 100.0 * c.up / NULLIF(c.up + c.down, 0),
        'known_coverage', (c.up + c.down)::numeric / NULLIF(c.expected, 0)
    ),
    'buckets', (SELECT jsonb_agg(to_jsonb(bucket) ORDER BY bucket_start) FROM buckets bucket),
    'recent_checks', COALESCE((
        SELECT jsonb_agg(to_jsonb(recent) ORDER BY slot_at DESC)
        FROM (SELECT * FROM samples ORDER BY slot_at DESC LIMIT 30) recent
    ), '[]'::jsonb),
    'recent_checks_truncated', c.recorded > 30,
    'events', COALESCE((
        SELECT jsonb_agg(to_jsonb(recent) ORDER BY slot_at DESC)
        FROM (SELECT * FROM events ORDER BY slot_at DESC LIMIT 20) recent
    ), '[]'::jsonb),
    'events_truncated', (SELECT count(*) > 20 FROM events)
)
FROM bounds b JOIN public.services s ON s.id = b.id
CROSS JOIN counts c
LEFT JOIN latest l ON true;
