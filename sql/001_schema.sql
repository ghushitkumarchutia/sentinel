CREATE TABLE public.schema_version (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    version integer NOT NULL CHECK (version > 0)
);

INSERT INTO public.schema_version (version) VALUES (1);

CREATE TABLE public.services (
    id text PRIMARY KEY CHECK (length(id) <= 63 AND id ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),
    label text NOT NULL CHECK (length(btrim(label)) > 0),
    kind text NOT NULL CHECK (kind IN ('tcp', 'http', 'https')),
    hostname text NOT NULL CHECK (length(hostname) BETWEEN 1 AND 253),
    ipv4 inet NOT NULL CHECK (family(ipv4) = 4 AND masklen(ipv4) = 32),
    port integer NOT NULL CHECK (port BETWEEN 1 AND 65535),
    path text,
    period_s smallint NOT NULL CHECK (period_s IN (60, 300)),
    active_from timestamptz NOT NULL,
    retired_at timestamptz,
    CHECK (
        (kind = 'tcp' AND path IS NULL)
        OR (kind IN ('http', 'https') AND path IS NOT NULL AND length(path) <= 256
            AND path LIKE '/%' AND path NOT LIKE '//%')
    ),
    CHECK (isfinite(active_from) AND active_from = date_trunc('minute', active_from, 'UTC')),
    CHECK (
        retired_at IS NULL
        OR (isfinite(retired_at) AND retired_at >= active_from
            AND retired_at = date_trunc('minute', retired_at, 'UTC'))
    )
);

CREATE TABLE public.checks (
    service_id text NOT NULL REFERENCES public.services (id) ON DELETE RESTRICT,
    slot_at timestamptz NOT NULL
        CHECK (isfinite(slot_at) AND slot_at = date_trunc('minute', slot_at, 'UTC')),
    observed_at timestamptz NOT NULL CHECK (isfinite(observed_at)),
    state text NOT NULL CHECK (state IN ('UP', 'DOWN', 'UNKNOWN')),
    reason_code text NOT NULL CHECK (length(reason_code) <= 64 AND reason_code ~ '^[a-z][a-z0-9_]*$'),
    dns_status text NOT NULL CHECK (dns_status IN ('ok', 'failed', 'unknown', 'skipped', 'not_applicable')),
    tcp_status text NOT NULL CHECK (tcp_status IN ('ok', 'failed', 'unknown', 'skipped', 'not_applicable')),
    tls_status text NOT NULL CHECK (tls_status IN ('ok', 'failed', 'unknown', 'skipped', 'not_applicable')),
    http_stage_status text NOT NULL
        CHECK (http_stage_status IN ('ok', 'failed', 'unknown', 'skipped', 'not_applicable')),
    selected_ip inet CHECK (family(selected_ip) = 4 AND masklen(selected_ip) = 32),
    dns_ms integer CHECK (dns_ms >= 0),
    tcp_ms integer CHECK (tcp_ms >= 0),
    tls_ms integer CHECK (tls_ms >= 0),
    http_ms integer CHECK (http_ms >= 0),
    http_status smallint CHECK (http_status BETWEEN 100 AND 599),
    tls_expires_at timestamptz
        CHECK (tls_expires_at IS NULL OR (isfinite(tls_expires_at) AND tls_status = 'ok')),
    PRIMARY KEY (service_id, slot_at)
);
