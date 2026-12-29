# Roskva integration requirements

**Status** — Engineering goals for full qualification. See the [release policy](releasing.md#release-policy) for RC and stable gates.
**Target** — ROS 2 Lyrical Luth
**Audience** — ROS application owners, fleet operators and integration maintainers
**Related documents** — [Architecture](architecture.md) · [Technical specification](technical-specification.md) · [Detailed design](design.md) · [Acceptance tests](acceptance-tests.md) · [Support and limits](readiness.md)

## Purpose and operating assumptions

A fleet operator should be able to add ROS telemetry to an existing robot, point it at an OpenTelemetry endpoint and investigate the robot in Grafana. Application teams may operate prebuilt nodes from other vendors. They may control deployment configuration while having no access to application source.

The portable baseline assumes an installed Lyrical runtime, access to the intended discovery domain and permission to read the selected endpoints. “Drop-in” means installing or starting the integration against that runtime without recompiling ROS, application packages or message definitions. A deployment may provide its existing custom interface packages. Grafana Alloy or an OpenTelemetry Collector may run on another machine.

## Platform coverage

The [active qualification goal](../qualification/README.md) covers four Ubuntu OS/CPU combinations. ARM32, Debian, RHEL, OpenEmbedded/Yocto, Intel macOS and Windows are deferred. The table defines engineering targets. See the [support matrix](readiness.md) for this candidate and the [release procedure](releasing.md) for the narrower publication scope.

The target comprises every platform and architecture combination below. Tiers describe upstream ROS support. Each project release must publish its own verification results. Tier 3 installations may already use a source-built ROS runtime. [Lyrical platform and middleware matrix](https://github.com/ros2/ros2_documentation/blob/lyrical/source/Releases/lyrical/supported-platforms.rst)

| Operating system | Target architectures and upstream tier |
|---|---|
| Ubuntu 26.04 | amd64 and arm64 T1 |
| Ubuntu 24.04 | amd64 and arm64 T3 |

## Release requirements

“Shall” denotes a requirement for full qualification of a target. The V identifiers refer to operator-visible scenarios in the [acceptance plan](acceptance-tests.md). They apply equally to competing implementations of this contract.

| ID | Release contract | Acceptance |
|---|---|---|
| R01 | An operator shall be able to start and stop graph, selected topic, service-event and log observation beside a running workload. Observation shall require no application edits, compiler, callback provider or node restart. | V1 |
| R02 | Each OS/CPU target above shall have a deployable artifact or image integration for its declared runtime profile. Publish separate observer and callback results identifying OS, CPU, ROS build, client runtime, RMW and executor/delivery paths. Exercise the selected middleware and discovery configuration. | V1, V7, V8, V9 |
| R03 | Export logs, metrics and traces through OTLP to a configurable endpoint. Supply gateway and Grafana provisioning that lets the operator query the three signals in self-managed Loki, Mimir and Tempo. | V2 |
| R04 | Preserve the source timestamp, severity, logger, body and available source location of received ROS logs. Preserve observation time and distinguish source time with an unknown or simulated clock. | V2, V10 |
| R05 | Report discovered nodes and endpoint counts. Traffic subscriptions require explicit selection. Report the agent's own received counts and inter-arrival gaps, with the coverage of visible publishers. | V3 |
| R06 | For a selected service, finalize each unambiguous clock-eligible client request/response pair once within the declared retention interval and collection session. Record its duration before span sampling. Classify missing, conflicting, expired and clock-ineligible evidence. | V4, V10 |
| R07 | Distinguish disabled, unavailable, partial coverage and zero observed receipts. Attribute data only to supported identities. Silence alone shall not establish publisher failure or remote introspection configuration. | V3, V4 |
| R08 | Bound memory for collection, buffering and correlation. Expose losses or an explicit unknown gap. Following a transient gateway outage or agent restart, resume telemetry from still-running traced nodes without relaunching the workload. | V5, V11 |
| R09 | Honor ROS access policy, support authenticated TLS export, protect credentials in diagnostics, and exclude ordinary message, request and response bodies from telemetry. ROS log text is intentional log content. | V6 |
| R10 | Support navigation by deployment identity and time. Enable direct links only with verified trace context. Bound metric series over the declared churn window for a fixed configuration. | V2, V6 |
| R11 | Qualify overhead against budgets recorded before each release test. Include callback start jitter against scheduled releases, deadline misses and throughput in addition to callback durations, CPU, memory and traffic. Require passing no-agent and telemetry-off baselines before enabling graph/log observation, selected traffic observation or callback capture in the target matrix. Exercise healthy and degraded collection. Check exported durations against an independent witness of the same callback boundary. | V5 |
| R12 | Every full target shall support timer, subscription and service-server callback timing on prebuilt dynamically linked rclcpp and standard rclpy workloads. Both a separate-process subscription and a composed intra-process C++ subscription in the stock component container are mandatory. One operator-requested relaunch may enable capture. Rollback shall preserve application binaries, components, source and message interfaces. | V7, V8, V9 |
| R13 | Identify each completed callback measurement by its actual timed boundary, entity kind, client library and process instance. Qualify single- and multi-threaded execution. Only evidence of invocation can establish that user code ran. Report additional executor families separately. | V7, V9, V10 |
| R14 | Preserve callback behavior, including argument passing, cancellation, return values and exceptions. Bound capture work and buffering. Incompatibility, missing telemetry and recoverable collector failures shall have explicit outcomes. A single operator launch request shall never cause a second workload start through automatic fallback or recovery. | V5, V7, V8, V11 |

## Qualification and language scope

A release may publish an observer-only artifact for a partially qualified profile. Advertise full platform support only after the required callback cases pass on that OS and CPU. A passing Linux amd64 run supplies no timing or loader evidence for Linux arm64, arm32, Windows or macOS. The target remains the entire table above. Identify untested combinations explicitly.

Graph, logs, topic observations and service metadata are available to any language runtime that exposes the corresponding ROS interfaces and permits access. The initial callback qualification covers rclcpp and rclpy. Rust, C, Go and other application runtimes can add coverage by demonstrating the same callback contract on specific runtime profiles. Cross-host topic causality, custom executors, statically linked clients and embedded interpreters each require independent evidence before a claim of support. Project implementation language is a design choice.
