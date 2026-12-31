# Roskva signal and compatibility specification

**Status** — Engineering contract for ROS 2 Lyrical. Check [current support](readiness.md) before deployment.

[Requirements](requirements.md) · [Architecture](architecture.md) · [Detailed design](design.md) · [Acceptance tests](acceptance-tests.md) · [Support and limits](readiness.md)

## Operator contract

Observation starts in the selected ROS discovery and security scope with graph collection enabled. Unprofiled observation enables logs by default. A [live observation profile](observation-profiles.md) requires explicit log opt-in, a severity floor and a logger allowlist. `--no-logs` suppresses the automatic reader in either mode. Explicit selections enable topic measurements and service introspection capture. Callback timing is separately enabled for the next launch of the selected node or container. A release exposes its effective configuration, source capabilities and current collection health locally, including during a gateway outage. OTLP/HTTP protobuf uses a configurable endpoint with per-signal routes for logs, metrics and traces. Support standard OTLP base endpoint, header and CA settings. [OTLP exporter configuration](https://opentelemetry.io/docs/specs/otel/protocol/exporter/)

## Signal contract

Roskva exports all three signals with service name `roskva-agent` and instrumentation scope `roskva`. The `ROSKVA_SCOPE` setting identifies the observed system through the `ros2.scope` resource attribute. Durations and inter-arrival gaps use seconds. Counts use unit `1`. Keep scope identity stable across the agent, Grafana data sources and dashboards.

| Input | Output | Meaning |
|---|---|---|
| ROS log | OTLP LogRecord | Preserve body, ROS severity text, mapped OTel severity, logger name and available source location. Set ObservedTimestamp at observation. Set Timestamp when the source is known to represent Unix time. Otherwise preserve the original stamp and its clock status as attributes. Include trace context only when verified. |
| ROS graph | `ros2.graph.nodes`, `ros2.graph.publishers`, `ros2.graph.subscriptions` gauges | Count discovered node entries and endpoint identities within scope. Exclude observation infrastructure's own entries. Reconcile removals and expose snapshot availability. A successful empty snapshot has value zero. |
| Selected nodes | `ros2.node.presence`, `ros2.node.instances`, `ros2.node.last_seen` | Scope each gauge to the fully qualified `ros2.node` name. Interpret visibility alongside observer freshness. |
| Profile context | `ros2.observer.*` gauges | Record poll time, interval, freshness, graph availability, deferred node count and effective log settings. [Metric units and state codes](#presence-signals) |
| Profiled topic receipt | `ros2.topic.last_receipt` | Unix seconds of the most recent actual receipt on this topic, absent until the first one. |
| Selected topic | `ros2.topic.observed.messages` monotonic counter and `ros2.topic.observed.gap` histogram | Count arrivals at the selected observer. Adjacent receipts on its monotonic clock form one gap sample. Reset gap history after subscription recreation. Preserve coverage alongside rates when only some visible writers match. |
| Eligible service pair | `ros2.service.round_trip.duration` histogram and sampled CLIENT span | Time from the client's REQUEST_SENT to its RESPONSE_RECEIVED, scoped to the service and one client request. An independent span is a root unless trustworthy parent context exists. |
| Eligible callback completion | `ros2.callback.duration` histogram and sampled INTERNAL span | Require an explicit boundary on the histogram. Use `ros2.executor.dispatch` for handler dispatch and `ros2.callback.invoke` for witnessed callable invocation. Report callback kind, client runtime and process identity on the span. Keep the two boundaries distinct in Mimir queries. |
| Profile decisions | `ros2.collection.events` by `reason` | Count accepted and filtered logs before transport. Unclassified logs are a subset of filtered logs. The first enabled poll initializes missing log counters to zero so a later decision has a baseline after export. Report admission changes without logger, topic or rule dimensions. [Reasons and limits](observation-profiles.md#operating-limits-and-failure-handling) |
| Collection health | Bounded status values, counters and local diagnostics | Distinguish valid measurements, incomplete/conflicting pairs, clock rejection, capture losses, sampled-out spans and export rejection. If a process or agent restart destroys the evidence needed to count losses, expose a gap of unknown size. |

OTel logs permit the original timestamp to be absent and define a separate timestamp for observation. This allows logs from a simulated run to retain their ROS stamp without placing simulation time on the backend's Unix timeline. [OTel log data model](https://opentelemetry.io/docs/specs/otel/logs/data-model/)

### Presence signals

The [presence contract](observation-profiles.md#m3-node-presence-and-freshness) defines transitions and the [local protocol](../protocol/README.md#profile-polls-and-freshness) defines input. All signals below are OTLP gauges. Correlate using the same `ros2.scope` and agent instance. The node gauges carry only `ros2.node`, the receipt gauge carries only `ros2.topic` and observer gauges have no point attributes. Times in seconds are doubles. State codes, flags, severity and counts are integers with unit `1`.

| OTLP name | Unit | Meaning |
|---|---|---|
| `ros2.node.presence` | 1 | 0 unknown, 1 waiting, 2 visible, 3 pending, 4 missing, 5 stale. |
| `ros2.node.instances` | 1 | Positive visible count or zero on valid absence. Omitted when unknown or stale. |
| `ros2.node.last_seen` | s | Last Unix poll time with a positive count, omitted before the first sighting. |
| `ros2.observer.last_poll` | s | Unix time of the last observation attempt, including discovery failure. |
| `ros2.observer.poll_interval` | s | Configured polling period, 0.1 to 20 seconds. |
| `ros2.observer.fresh` | 1 | 1 while age is strictly below three periods, otherwise 0. |
| `ros2.observer.graph_available` | 1 | 1 only for a fresh successful graph observation. |
| `ros2.observer.deferred_nodes` | 1 | Number of excess or overlong node matches on this poll. Zero on graph failure. |
| `ros2.observer.logs_enabled` | 1 | 1 if the shared log reader was created, otherwise 0. |
| `ros2.observer.log_min_severity` | 1 | Effective ROS level 10, 20, 30, 40 or 50. Zero with the reader disabled. |
| `ros2.topic.last_receipt` | s | Host Unix receipt time. Subsequent coverage reports retain this value for quiet topics. The line expires after 30 seconds without further evidence. |

Point timestamps for node and observer gauges use the original poll time. On expiry only presence, freshness and graph availability change, timestamped at the three-period deadline. Repeated exports cannot renew evidence. Query the latest state, always mask historical counts when unknown or stale, and compare wall time to the last poll even if the last stored freshness value is 1. If both processes stop there is no writer to send a final transition. A retired wildcard can still appear in backend history. Require its presence sample to correspond to the current poll before displaying a current row.

### Grafana query contract

The [M4 controls](observation-profiles.md#m4-grafana-workflow) select existing signals. Use escaped, anchored label matches and explicit slash boundaries. Resolve names from `ros2_node` and `ros2_topic`. Keep `ros2_logger` and `severity_text` as Loki metadata filters after the scope and service selector. A query failure must remain distinct from a successful zero-match count.

- Evaluate instant requests at the range end and history at each query step. Match observer signals on `ros2_scope`, `instance` and optional `robot_id`. Keep the fully qualified node name for each row. Merge table results on shared identity and time. Convert last sighting from Unix seconds to milliseconds for the browser.
- A valid fresh poll requires the agent flag and an age below three configured periods. Allow up to one millisecond of future skew for backend timestamp truncation. Clamp displayed ages at zero. Stale overrides graph failure, which overrides node state. Suppress current instance and missing counts in both cases. Remove rows older than the latest poll. Only presence may carry a later stale-transition timestamp.
- Use the same state expression in the table and timeline. The default timeline requests one-second steps. Sampling can hide shorter transitions, especially over wider ranges. The separate empty-range indicator is a display value of −1, never a node state. When zoomed between polls, the backend can still return a prior poll from lookback. After lookback, absent series provide no current evidence.
- Suppress domain and coverage gauges and last-receipt ages after 30 seconds without a report or during known graph failure or staleness. Unprofiled domain and topic reports use their own expiry. Silent topics retain the last actual receipt while fresh coverage reports continue. A missing receipt has no numeric age. No frequency threshold or node alarm is inferred.
- Forwarding policy uses the last fresh poll even during graph failure. Display disabled at zero, the ROS minimum at 10–50 and stale at −1. Log decision increases are per agent and reason over the chosen window. Count matching Loki records across selected scopes over the entire range, independently of the log viewer's line limit.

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
