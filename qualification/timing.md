# V5 workload timing

This [stable release gate](../docs/releasing.md#stable-timing-qualification) covers the 100 Hz rclpy wheel with Fast DDS on representative Ubuntu 26.04 AMD64 and physical ARM64. Run a separate campaign per target. Numbered RCs defer this gate and carry no timing guarantee.

## Freeze the plan

1. Use the exact release runtime ZIP and its clean extraction on the matching CPU. Work from the same source revision. Activate Lyrical with the packaged rclpy profile and `opentelemetry-proto`.
2. Copy the [control plan](timing/target-vm-control.json) to `frozen-target-plan.json`. Set `classification` to `representative-target`, record hardware, scheduler load, topology, domain and interfaces, and set three repetitions. Retain the [wheel limits](timing/example-limits.json) unchanged.
3. Start the operator's Collector in the same Linux network namespace with one explicit `--config` file. Put its SHA-256 in `deployment_config_sha256`. Record included configuration and environment separately. Use a numeric loopback endpoint. The runner checks the socket, PID, start time, executable and configuration.
4. Set deployment budgets before measuring. Keep the frozen plan, identities and raw captures private.

| `budgets` key | Required units and scope |
|---|---|
| `cpu_percent_one_core`, `peak_rss_bytes` | Each is an object with `wheel`, `agent`, `observer`, `gateway`. CPU is the percentage of one core averaged over the grid bracket, RSS is bytes. The observer runs in graph and selected modes. |
| `interfaces` | One object per selected interface, each with `rx_bytes`, `tx_bytes`, `rx_packets`, `tx_packets`. Ceilings apply to the whole release bracket. |
| `p99_callback_us`, `p99_release_to_finish_us` | Per-case p99 duration of the independently witnessed workload body and of scheduled release to body completion in microseconds. |
| `capture_peak_rss_increase_bytes` | Nonnegative difference between wheel process peaks in that mode and its paired off-mode wheel, in bytes. |
| `upstream_body_bytes`, `all_attempt_body_bytes` | OTLP protobuf request-body bytes forwarded to the gateway and attempted at the fault relay, respectively, for requests beginning inside the release grid. |
| `recovery_ms` | Upper bound on time from pressure ending or gateway access being restored to acknowledged transport plus a fresh signal in the selected mode. |

## Run the complete Linux target matrix

Set `CORE_ZIP`, `EXTRACTED_CORE`, `GATEWAY_PID` and `GATEWAY_CONFIG` for this host. Run from the source root with a fresh output directory. Substitute the actual loopback endpoint.

```bash
just qualify timing \
  --plan frozen-target-plan.json --product-root "$EXTRACTED_CORE" \
  --reference-archive "$CORE_ZIP" --gateway-pid "$GATEWAY_PID" \
  --gateway-endpoint http://127.0.0.1:4318 --gateway-config "$GATEWAY_CONFIG" \
  --out new-target-measurement
python3 qualification/timing/target_score.py new-target-measurement --out independent-score.json
```

| Stage | Trials | Prerequisite to advance |
|---|---:|---|
| Ordinary wheel without agent or adapter | 3 | Every clock, identity, workload and applicable wheel budget check passes. |
| Telemetry off with the test agent, relay and fault generator | 9 | Every healthy, saturated and outage control passes the absolute and relative limits, resource, signal and recovery checks. |
| Graph/logs, selected traffic and strict callback capture | 27 | Independently replay the entire 39-trial campaign. |

A failed or incomplete prerequisite stops acquisition. Retain `ordinary-score.json`, `off-score.json` and `score.json` as produced. Diagnose the failure and start a fresh baseline after a documented correction. Preserve every attempt.

## Interpret the evidence

- **Timing** — Each trial schedules 500 releases. Require one ordered interpreter entry and return per invocation, including the guard. Verify clock brackets within 25 µs and both span boundaries within 250 µs. Start delay plus duration must equal release-to-finish exactly. The deadline decision must agree even within tolerance. Reconcile cumulative histograms and any missing spans.
- **Pressure and outage** — Reconcile admissions and drops across four streams offering 81,920 records per degraded case. Check HTTP 503 responses during the outage, loss accounting, a fresh health marker and fresh mode-specific telemetry after recovery. The workload must continue.
- **Resources** — Peak RSS uses the greater of sampled RSS and lifetime `VmHWM`. Interface totals include other traffic in the namespace. Distinguish OTLP body bytes from link traffic.
- **Review** — Run `python3 qualification/timing/wheel_totals.py new-target-measurement` for planned, covered and missed releases. Only independent replay of the complete schema 4 campaign against the exact products can support stable promotion.

## Diagnostics

Use [paired timing](../launch/tests/timing_smoke.py), [fault conditions](timing/conditions.py), [gateway counters](timing/gateway_usage.py) and the [callable audit](timing/callable_audit.py) to isolate discrepancies. For a VM control, supply the original control plan and `--collector /path/to/otelcol` instead of the three gateway arguments.

The [scorer fixture](timing/fixtures/vm-score-inputs.tar.gz) contains sanitized JSON and NDJSON from a synthetic ARM64 VM control. It preserves observations, limits, OTLP samples and known failures. [Regression tests](timing/test_target_score.py) replay it without host identifiers or original logs. It cannot qualify a deployment.
