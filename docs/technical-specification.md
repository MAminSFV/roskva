# Roskva signal and compatibility specification

**Status** — Engineering contract for ROS 2 Lyrical. Check [current support](readiness.md) before deployment.

[Requirements](requirements.md) · [Architecture](architecture.md) · [Detailed design](design.md) · [Acceptance tests](acceptance-tests.md) · [Support and limits](readiness.md)

## Operator contract

Observation starts in the selected ROS discovery and security scope with graph and log collection enabled. Explicit selections enable topic measurements and service introspection capture. Callback timing is separately enabled for the next launch of the selected node or container. A release exposes its effective configuration, source capabilities and current collection health locally, including during a gateway outage. OTLP/HTTP protobuf uses a configurable endpoint with per-signal routes for logs, metrics and traces. Support standard OTLP base endpoint, header and CA settings. [OTLP exporter configuration](https://opentelemetry.io/docs/specs/otel/protocol/exporter/)

## Signal contract

Roskva exports all three signals with service name `roskva-agent` and instrumentation scope `roskva`. The `ROSKVA_SCOPE` setting identifies the observed system through the `ros2.scope` resource attribute. Durations and inter-arrival gaps use seconds. Counts use unit `1`. Keep scope identity stable across the agent, Grafana data sources and dashboards.

| Input | Output | Meaning |
|---|---|---|
| ROS log | OTLP LogRecord | Preserve body, ROS severity text, mapped OTel severity, logger name and available source location. Set ObservedTimestamp at observation. Set Timestamp when the source is known to represent Unix time. Otherwise preserve the original stamp and its clock status as attributes. Include trace context only when verified. |
| ROS graph | `ros2.graph.nodes`, `ros2.graph.publishers`, `ros2.graph.subscriptions` gauges | Count discovered node entries and endpoint identities within scope. Exclude observation infrastructure's own entries. Reconcile removals and expose snapshot availability. A successful empty snapshot has value zero. |
| Selected topic | `ros2.topic.observed.messages` monotonic counter and `ros2.topic.observed.gap` histogram | Count arrivals at the selected observer. Adjacent receipts on its monotonic clock form one gap sample. Reset gap history after subscription recreation. Preserve coverage alongside rates when only some visible writers match. |
| Eligible service pair | `ros2.service.round_trip.duration` histogram and sampled CLIENT span | Time from the client's REQUEST_SENT to its RESPONSE_RECEIVED, scoped to the service and one client request. An independent span is a root unless trustworthy parent context exists. |
| Eligible callback completion | `ros2.callback.duration` histogram and sampled INTERNAL span | Require an explicit boundary on the histogram. Use `ros2.executor.dispatch` for handler dispatch and `ros2.callback.invoke` for witnessed callable invocation. Report callback kind, client runtime and process identity on the span. Keep the two boundaries distinct in Mimir queries. |
| Collection health | Bounded status values, counters and local diagnostics | Distinguish valid measurements, incomplete/conflicting pairs, clock rejection, capture losses, sampled-out spans and export rejection. If a process or agent restart destroys the evidence needed to count losses, expose a gap of unknown size. |

OTel logs permit the original timestamp to be absent and define a separate timestamp for observation. This allows logs from a simulated run to retain their ROS stamp without placing simulation time on the backend's Unix timeline. [OTel log data model](https://opentelemetry.io/docs/specs/otel/logs/data-model/)

### Evidence and measurement rules

- **Coverage.** Scope includes discovery domain and collection owner. For a selected topic report visible and matched writer counts when supported. An active, fully matched subscription can report zero observed receipts. Partial, stale and unavailable coverage remain visible. A quiet service event topic with no independent status source provides no evidence about remote introspection settings.
- **Service correlation.** Match the fully qualified service, scope, client GID and sequence number. Accept either client event order. Require verified common time provenance and a continuous segment suitable for physical latency and Unix placement. Without such evidence, report the clock limitation. Ignore exact repeats. A contradictory duplicate before completion invalidates that retained key. The first complete eligible pair is final. A later conflict for a retained finalized key increments a diagnostic. Advertise the finite deduplication horizon and reset or eviction gaps. [Executable service model](../qualification/README.md#reference-models)
- **Callback timing.** A completion belongs to one process incarnation, entity generation and invocation. Use elapsed time from one monotonic clock. A coroutine's measured callable interval includes suspension. A skipped callable may yield a genuine dispatch. It cannot yield a callable measurement. A qualified monotonic interval can contribute a histogram sample even if Unix placement for Tempo is unavailable.
- **Sampling.** Each accepted observation contributes exactly one sample per measured boundary before span sampling. With 0% sampling, eligible measurements still populate duration histograms. Report loss before measurement independently of sampling and export loss. These counts describe collection at the agent, subject to declared retention and gaps. Transport retries can duplicate data at a receiver after an ambiguous acknowledgement.
- **Attribution and cardinality.** Retain proven origin separately from observer identity. Keep invocation IDs, process incarnations, GIDs, sequence numbers and free text out of indexed metric dimensions and Loki stream labels. Bound configured topic/service dimensions and the distinct output series over a declared window. Unresolved entity attribution remains visible in diagnostics.

## Compatibility claims

Report observer and callback capabilities separately. A callback capability record identifies the OS, CPU/ABI, ROS and client-library build, executor family and threading mode, callback kind, delivery path, boundary and evidence for that combination. Separate registered/available capabilities from active coverage for a running process. An unqualified runtime, an idle qualified component and a disconnected provider should look different to an operator.

Every callback-supported platform must include a stock C++ component container receiving data by intra-process subscription, with dispatch attributable to that subscription. Every full target must also meet the other standard rclcpp and rclpy cases in R12–R14. Other executor families, including Lyrical's events-based component-container option, carry their own evidence. Language-neutral observation uses public ROS interfaces and needs no application SDK. [Requirements and OS/CPU matrix](requirements.md) · [Lyrical component container](https://github.com/ros2/rclcpp/blob/lyrical/rclcpp_components/src/component_container.cpp)

## Verification

The [acceptance plan](acceptance-tests.md) owns scenario definitions, independent witnesses, pass conditions and release evidence. The [reference model](../qualification/README.md#reference-models) establishes properties of the service-correlation rule. No runtime compatibility or timing result follows from that proof alone.
