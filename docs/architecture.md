# Architecture

The [Python CLI](../roskva) supervises local telemetry processes. The [observer](ros.md#observation) uses rclpy to join the ROS domain. A separately enabled [Python hook](ros.md#managed-launch) or [C++ companion](../native/README.md) runs inside the selected workload. The observer can run independently of both hooks.

```mermaid
flowchart LR
    ros["ROS graph and selected streams"] --> observer["Python observer"]
    workload["Workload with optional callback adapter"] -->|Loopback| agent["Rust agent"]
    observer -->|Loopback| agent
    agent -->|OTLP over HTTP| gateway["Collector or gateway"]
```

The agent authenticates [local producer frames](../protocol/README.md), correlates events, aggregates metrics and exports logs, metrics and traces on separate workers. Export credentials belong to the agent. The observer and adapters receive the local producer token. See [implementation details](design.md#implementation-and-deployment) and [current support](readiness.md).

## Deployment

Run one observer per discovery scope to avoid duplicate graph and log collection. Use a host-local agent for callback providers. Several robots can share a gateway. Separate the collector's identity from the robot or process that produced an event.

| Component | Responsibility |
|---|---|
| [Python CLI](../roskva_cli/main.py) | Inspect the active ROS environment, supervise the agent and observer, and optionally start a workload. |
| [ROS adapters](../adapters) | Use installed ROS interfaces to observe a domain or instrument a matching process at launch. C++ is needed only for native integrations. |
| [Rust agent](../src/README.md) | Validate local records, correlate service pairs, aggregate metrics and send OTLP. It can replay records without ROS. |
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
