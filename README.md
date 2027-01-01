# Roskva

Roskva brings OpenTelemetry to ROS 2 Lyrical without changing your nodes. A Python observer counts visible nodes and endpoints, tracks selected topics and reads service events when introspection is available. A Rust agent exports metrics, logs and traces over OTLP/HTTP.

**The 0.1.0-rc.4 candidate targets supervised evaluation on Ubuntu 26.04, AMD64 and ARM64.** Keep safety and deadline decisions independent of the telemetry. See [support and limits](docs/readiness.md).

## Try it from source

Use Bash on a machine with ROS 2 Lyrical, rclpy, Python 3.11 or newer, [just](https://just.systems/) and rustup. Run from the project root in the same ROS domain as your application.

```bash
just build
source /opt/ros/lyrical/setup.bash
./roskva doctor
./roskva preview
```

`preview` joins discovery briefly and prints counts without exporting data. If you have a trusted native package, follow the [installation guide](GETTING_STARTED.md#installation) and use `roskva` without the `./` prefix.

In this checkout, use `./roskva preview --list` to inspect names. [Observation profiles](docs/observation-profiles.md) let you validate a YAML file offline, preview the selection and run `./roskva observe --local --config navigation.yaml` with per-node presence, filtered topic receipts and selective ROS logs. Profiles default to logs off.

## See the graph in Grafana

On a private test host with Docker Compose v2, run the optional dashboard and follow the printed link to **Domain · visible nodes**.

```bash
./roskva dashboard up
./roskva observe --local --no-logs
```

For a [profiled run](docs/dashboard.md#investigate-a-missing-planner), click a node name to inspect its presence timeline, then zoom into a transition to compare topic receipts and forwarded ROS logs. Check observer freshness first.

Press Ctrl+C to stop observation, then run `./roskva dashboard stop`. The robot keeps running. Without a profile or `--no-logs`, the observer also exports visible `/rosout` messages and source locations. Review the [data boundary](GETTING_STARTED.md#observe-a-system) before enabling logs.

You can also use an [existing collector](GETTING_STARTED.md#existing-otlp-collector). Callback timing requires a separate launch with a matching [Python profile](docs/ros.md#managed-launch) or [C++ companion](native/README.md).

## Project guide

| Goal | Start here |
|---|---|
| Install, troubleshoot or remove the tools | [Operator guide](GETTING_STARTED.md) · [Signed APT](deployment/apt/README.md) |
| Run a planning example | [Nav2 demo](docs/dashboard.md#nav2-demo) |
| Understand the data | [Architecture](docs/architecture.md) · [Local protocol](protocol/README.md) · [Dashboard](docs/dashboard.md) |
| Build and test changes | [Contributing](CONTRIBUTING.md) · [Qualification](qualification/README.md) |
| Prepare packages | [Build and release](docs/releasing.md) · [Package names and versions](docs/package-ownership.md) |

## License

Copyright 2026 M. Amin Safavi. Original project code and documentation use the [Apache License 2.0](LICENSE). See the [project notice](NOTICE), [third-party notices](THIRD_PARTY_NOTICES.txt) and [package ownership guide](docs/package-ownership.md).
