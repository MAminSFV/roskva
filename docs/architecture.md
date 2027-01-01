# Architecture

The [Python CLI](../roskva) supervises local telemetry processes. The [observer](ros.md#observation) uses rclpy to join the ROS domain. A separately enabled [Python hook](ros.md#managed-launch) or [C++ companion](../native/README.md) runs inside the selected workload. The observer can run independently of both hooks.

```mermaid
flowchart LR
    ros["ROS graph and selected streams"] --> observer["Python observer"]
    observer <-->|In process| policy["Rust profile engine"]
    workload["Workload with optional callback adapter"] -->|Loopback| agent["Rust agent"]
    observer -->|Loopback| agent
    agent -->|OTLP over HTTP| gateway["Collector or gateway"]
```

The agent authenticates [local producer frames](../protocol/README.md), correlates events, aggregates metrics and exports logs, metrics and traces on separate workers. Export credentials belong to the agent. The observer and adapters receive the local producer token. See [implementation details](design.md#implementation-and-deployment) and [current support](readiness.md).

## Deployment

The [Rust profile engine](../src/profile/mod.rs) builds as a library shared by the standalone executable and the observer. Offline validation and preview use the executable without starting transport. The same bounded YAML decoder and selector run in process during live observation. The supervisor passes validated bytes via a private stdin descriptor. The observer owns one opaque native session and supplies graph snapshots through a versioned C ABI. Rust retains admission state, tracks per-name visibility, limits distinct names and evaluates logger names and severity. The ROS adapter owns discovery, authorized subscriptions and callbacks. It constructs log records only after admission. Raw discovery inventories and rejected logs stay outside the telemetry stream. See the [profile contract and acceptance gates](observation-profiles.md).

The [native presence tracker](../src/profile/presence.rs) owns the disappearance and recovery transitions. A missing graph resets node absence evidence while leaving topic readers intact. The adapter forwards one complete [profile poll](../protocol/README.md#profile-polls-and-freshness) per attempt. The [agent view](../src/telemetry/observation.rs) replaces the previous snapshot as a unit and calculates freshness when generating both authenticated status and OTLP. A monotonic clock advances age between polls. A transport gap can therefore become stale even when callback traffic continues.

Run one observer per discovery scope to avoid duplicate graph and log collection. Use a host-local agent for callback providers. Several robots can share a gateway. Separate the collector's identity from the robot or process that produced an event.

| Component | Responsibility |
|---|---|
| [Python CLI](../roskva_cli/main.py) | Inspect the active ROS environment, supervise the agent and observer, and optionally start a workload. |
| [Rust profile engine](../src/profile/mod.rs) | Validate YAML, match resolved names, track node visibility, admit live topics and decide which ROS logs to keep. |
| [ROS adapters](../adapters) | Use installed ROS interfaces to observe a domain or instrument a matching process at launch. C++ is needed only for native integrations. |
| [Rust agent](../src/README.md) | Validate local records, correlate service pairs, aggregate metrics and send OTLP. It can replay records without ROS. |
| [Rust dashboard compiler](../examples/grafana/main.rs) | Share presence codes and expiry limits with the agent. Generate a static Grafana definition for packaging. |
| [Optional dashboard](dashboard.md) | Route OTLP to Mimir, Loki and Tempo and query the results through Grafana. |

## Client service events at cold start

The passive observer can join an already-running domain. A volatile service event emitted before its DDS reader matches can leave a gap in the first call. The Linux rclpy prototype offers a second acquisition path at the client's next launch. The client must already emit introspection metadata. A scoped provider checks the selected service and exports the original source timestamps to the local agent. Both paths use the existing service correlator. Assign each service to one capture path per agent so its request and response share a clock epoch. The observer can continue collecting the graph, logs, topics and other services. [Prototype activation and signed-grant rules](ros.md#client-service-events)

## Failure ownership

| Event | Owner and outcome |
|---|---|
| Unrecognized runtime or incompatible package before launch | The launcher reports unavailable coverage and can select the ordinary workload under the documented launch policy. |
| Missing evidence after workload launch | The host agent reports degraded coverage. The existing process or its deployment supervisor owns workload lifecycle. Telemetry recovery never issues another workload start. |
| Buffer saturation or local agent restart | Capture stays bounded. Re-establish the local collection session, expose the gap and resume while the workload continues. |
| Gateway outage | Agent applies bounded buffering and retry. Health remains available locally and loss accounting resumes upstream when connectivity returns. |

See the [design](design.md) for failure handling and the [signal contract](technical-specification.md) for measurement rules. Use the [qualification plan](../qualification/README.md) to evaluate a new target.

## Maintaining the Grafana dashboard

The [Rust compiler](../examples/grafana/main.rs) separates [signal expressions](../examples/grafana/queries.rs), [control dependencies](../examples/grafana/variables.rs), [panel layout](../examples/grafana/panels.rs), [node views](../examples/grafana/nodes.rs) and [related signals](../examples/grafana/signals.rs). Run `just dashboard-json` after edits. Include the resulting [provisioned JSON](../deployment/grafana/dashboards/ros2.json) with the source change. `just lint` and the clean release build compare the generated bytes. Installed operators load static JSON without the compiler. The [dashboard checks](../qualification/README.md#profile-dashboard) verify its behavior against independent fixtures.
