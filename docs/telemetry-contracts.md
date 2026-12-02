# Telemetry contracts

## Metrics (allowlisted names; label `service`)
| Metric | Unit | Healthy | Faulted (simulator) |
|---|---|---|---|
| `http_requests_5xx_rate` | ratio (0–1) | 0.001 | 0.24 |
| `http_request_latency_p95` | ms | 120 | 2400 |
| `pg_stat_activity_active_connections` (service=postgres) | count | 26 | 100 |
| `pg_pool_wait_time_ms` (service=order-service) | ms | 4 | 4800 |

Thresholds (`agents/domain.py`): 5xx ≥ 0.05, p95 ≥ 1000 ms, pool wait > 1000 ms, connections ≥ 95.
Recovery thresholds: 5xx < 0.05, pool wait < 100 ms, connections < 95.

## Adapters
| Adapter | Source label | Notes |
|---|---|---|
| `PrometheusTelemetryAdapter` | `prometheus` | `GET /api/v1/query` with a **range-vector selector** (`metric{service="x"}[Ns]`) so datapoints carry their real scrape timestamps. `query_range` is deliberately not used: it stamps carried-forward stale values with the step time and would defeat freshness checks. |
| `HttpLogBackendAdapter` | `log_backend_http` | `GET /telemetry/logs?service_id=&limit=` |
| `CompositeTelemetryAdapter` | – | Prometheus metrics + HTTP logs (selected when `USE_MOCK_TELEMETRY=false`) |
| `SimulatorHttpTelemetryAdapter` | `prometheus_http` | parses the simulator `/metrics` text directly |
| `MockTelemetryAdapter` | `mock` | shares a `MockEnvironment` with the mock executor, so a live mock remediation really clears the mock fault |

## Error semantics
Every adapter returns a structured `error` (`NO_DATA`, `PROMETHEUS_UNAVAILABLE`,
`PROMETHEUS_QUERY_ERROR`, `PAYLOAD_TOO_LARGE`, `HTTP_METRICS_ERROR`, `HTTP_LOGS_ERROR`, …) with a
`retryable` flag. **Absence of data is never converted into a value** (the previous implementation
returned `0.0`, i.e. "healthy"). NaN/Inf samples are dropped. Responses larger than
`TELEMETRY_MAX_PAYLOAD_BYTES` are refused; bounds: ≤ 5 metric points, ≤ 10–20 log lines.

## Freshness rule for verification
A sample counts only if **every** datapoint is newer than the moment the action finished (no
tolerance — on clock skew it fails safe), and consecutive counted samples must come from distinct
scrapes. Polling is bounded (`4 × VERIFICATION_SAMPLES` polls, `VERIFICATION_INTERVAL_SECONDS` apart);
timeouts escalate. Live evidence: with a 10 s scrape interval verification took ~18 s.
