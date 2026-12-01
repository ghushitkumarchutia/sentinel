"use strict";

const serviceSelect = document.getElementById("service-select");
const windowSelect = document.getElementById("window-select");
const reportSection = document.getElementById("service-report");
const notice = document.getElementById("notice");
const number = new Intl.NumberFormat("en", { maximumFractionDigits: 2 });
const stageLabels = {
  ok: "OK",
  failed: "Failed",
  unknown: "Unknown",
  skipped: "Skipped",
  not_applicable: "Not applicable",
};
let pendingRequest = null;

function byId(id) {
  return document.getElementById(id);
}

function text(id, value) {
  byId(id).textContent = value;
}

function formatTime(value) {
  return `${value.slice(0, 19).replace("T", " ")} UTC`;
}

function timeLabel(value) {
  if (value === null) return "—";
  const time = document.createElement("time");
  time.dateTime = value;
  time.textContent = formatTime(value);
  return time;
}

function duration(milliseconds) {
  return milliseconds === null ? "—" : `${number.format(milliseconds)} ms`;
}

function percent(value) {
  return value === null ? "No data" : `${number.format(value)}%`;
}

function stateBadge(state) {
  const badge = document.createElement("span");
  badge.className = "state";
  badge.dataset.state = state;
  badge.textContent = state;
  return badge;
}

function replaceRows(id, rows) {
  const table = byId(id);
  table.replaceChildren();
  for (const values of rows) {
    const row = document.createElement("tr");
    for (const value of values) {
      const cell = document.createElement("td");
      cell.append(value ?? "—");
      row.append(cell);
    }
    table.append(row);
  }
}

function renderDiagnostics(report) {
  const latest = report.latest;
  byId("diagnostics").hidden = latest === null;
  byId("diagnostics-empty").hidden = latest !== null;
  if (latest !== null) {
    text("reason", latest.reason_code);
    text("selected-ip", latest.selected_ip ?? "—");
    text("http-status", latest.http_status ?? "—");
    replaceRows("stage-rows", [
      ["DNS", stageLabels[latest.dns_status], duration(latest.dns_ms)],
      ["TCP", stageLabels[latest.tcp_status], duration(latest.tcp_ms)],
      ["TLS", stageLabels[latest.tls_status], duration(latest.tls_ms)],
      ["HTTP", stageLabels[latest.http_stage_status], duration(latest.http_ms)],
    ]);
  }

  byId("certificate").hidden = report.service.kind !== "https";
  if (report.service.kind !== "https") return;
  const expiry = latest?.tls_expires_at ?? null;
  const previous = report.last_verified_tls;
  const previousOnly = expiry === null && previous !== null;
  text(
    "expiry-label",
    previousOnly ? "Last verified expiry" : "Certificate expiry",
  );
  byId("expiry-time").replaceChildren(
    timeLabel(expiry ?? previous?.expires_at ?? null),
  );
  text(
    "expiry-note",
    previousOnly
      ? `Verified ${formatTime(previous.verified_at)}. Latest check lacks a verified certificate.`
      : expiry === null
        ? "No verified certificate yet."
        : "",
  );

  const remaining =
    expiry === null ? null : Date.parse(expiry) - Date.parse(report.as_of);
  const warning = byId("expiry-warning");
  const showWarning = remaining !== null && remaining <= 14 * 24 * 60 * 60 * 1000;
  warning.hidden = !showWarning;
  warning.textContent = showWarning
    ? remaining <= 0
      ? "Recorded expiry has passed."
      : "Expires within 14 days."
    : "";
}

function renderLatency(report) {
  const buckets = report.buckets;
  const peak = Math.max(
    1,
    ...buckets.map((bucket) => bucket.mean_http_ms ?? 0),
  );
  const hasSamples = buckets.some((bucket) => bucket.sample_count > 0);
  const isHttp = report.service.kind !== "tcp";
  byId("latency-chart").hidden = !hasSamples;
  byId("latency-empty").hidden = hasSamples;
  byId("bucket-details").hidden = !isHttp;
  text(
    "latency-empty",
    isHttp
      ? "No successful HTTP samples in this window."
      : "HTTP response time applies to HTTP and HTTPS checks.",
  );

  text("chart-max", duration(peak));
  const labelStart = report.window === "24h" ? 5 : 11;
  text("chart-start", report.window_start.slice(labelStart, 16).replace("T", " "));
  text("chart-end", `${report.window_end.slice(labelStart, 16).replace("T", " ")} UTC`);
  byId("latency-bars").replaceChildren(
    ...buckets.map((bucket) => {
      const slot = document.createElement("div");
      slot.className = "bar-slot";
      if (bucket.mean_http_ms !== null) {
        const bar = document.createElement("span");
        bar.className = "bar";
        bar.style.height = `${(100 * bucket.mean_http_ms) / peak}%`;
        bar.title = `${formatTime(bucket.bucket_start)} · ${duration(bucket.mean_http_ms)} · ${bucket.sample_count} samples`;
        slot.append(bar);
      }
      return slot;
    }),
  );
  replaceRows(
    "bucket-rows",
    buckets.map((bucket) => [
      timeLabel(bucket.bucket_start),
      bucket.sample_count,
      duration(bucket.mean_http_ms),
    ]),
  );
}

function renderHistory(report) {
  const { recent_checks: checks, events } = report;
  byId("checks-empty").hidden = checks.length > 0;
  byId("checks-table").hidden = checks.length === 0;
  byId("checks-truncated").hidden = !report.recent_checks_truncated;
  replaceRows(
    "check-rows",
    checks.map((check) => [
      timeLabel(check.observed_at),
      stateBadge(check.state),
      check.reason_code,
      check.http_status,
    ]),
  );
  byId("events-empty").hidden = events.length > 0;
  byId("events-table").hidden = events.length === 0;
  byId("events-truncated").hidden = !report.events_truncated;
  replaceRows(
    "event-rows",
    events.map((event) => [
      timeLabel(event.observed_at),
      event.type === "failure" ? "Failure" : "Recovery",
      event.gap ? "Gap between known checks" : "—",
    ]),
  );
}

function renderReport(report) {
  const { service, summary, latest } = report;
  byId("snapshot-time").replaceChildren(timeLabel(report.as_of));
  byId("snapshot").hidden = false;
  text("service-name", service.label);
  text("current-state", report.current_status);
  byId("current-state").dataset.state = report.current_status;
  text(
    "endpoint",
    `${service.kind.toUpperCase()} · ${service.hostname}:${service.port}${service.path ?? ""}`,
  );
  byId("last-observation").replaceChildren(
    timeLabel(latest?.observed_at ?? null),
  );
  byId("last-state").hidden = report.current_status !== "STALE";
  text(
    "last-state",
    latest === null ? "" : `Last observed state ${latest.state}`,
  );
  text("cadence", `Checks every ${service.period_s} s`);
  text(
    "history-window",
    `Completed slots from ${formatTime(report.window_start)} to ${formatTime(report.window_end)} (exclusive)`,
  );

  text("availability", percent(summary.observed_availability_pct));
  text(
    "availability-count",
    `${number.format(summary.up)} / ${number.format(summary.known)} known checks were UP`,
  );
  text(
    "coverage",
    percent(
      summary.known_coverage === null ? null : 100 * summary.known_coverage,
    ),
  );
  text(
    "coverage-count",
    `${number.format(summary.known)} / ${number.format(summary.expected)} expected slots had a known result`,
  );
  text("unknown-count", number.format(summary.unknown));
  text("missing-count", number.format(summary.missing));

  renderDiagnostics(report);
  renderLatency(report);
  renderHistory(report);
  reportSection.hidden = false;
}

async function readJson(path, signal) {
  const response = await fetch(path, { signal, cache: "no-store" });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

async function refresh() {
  pendingRequest?.abort();
  const request = new AbortController();
  pendingRequest = request;
  const previousSelection = serviceSelect.value;
  reportSection.hidden = true;
  byId("snapshot").hidden = true;
  notice.hidden = false;
  notice.classList.remove("error");
  notice.textContent = "Loading monitoring data…";

  try {
    const { services } = await readJson("/api/v1/services", request.signal);
    if (request.signal.aborted) return;
    serviceSelect.replaceChildren(
      ...services.map(({ id, label }) => new Option(label, id)),
    );
    serviceSelect.disabled = services.length === 0;
    if (services.length === 0) {
      notice.textContent = "No active services.";
      return;
    }
    if (services.some(({ id }) => id === previousSelection)) {
      serviceSelect.value = previousSelection;
    }
    const id = encodeURIComponent(serviceSelect.value);
    const window = encodeURIComponent(windowSelect.value);
    const report = await readJson(
      `/api/v1/services/${id}?window=${window}`,
      request.signal,
    );
    if (request.signal.aborted) return;
    renderReport(report);
    notice.hidden = true;
  } catch {
    if (!request.signal.aborted) {
      notice.classList.add("error");
      notice.textContent =
        "Monitoring data is unavailable. Use Refresh to try again.";
    }
  } finally {
    if (pendingRequest === request) pendingRequest = null;
  }
}

serviceSelect.addEventListener("change", refresh);
windowSelect.addEventListener("change", refresh);
byId("refresh").addEventListener("click", refresh);
setInterval(() => {
  if (!document.hidden && pendingRequest === null) refresh();
}, 60000);
refresh();
