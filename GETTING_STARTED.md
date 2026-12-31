# Roskva · Getting started

Observe a running ROS 2 Lyrical system in a test domain. Start with discovery, then choose local Grafana or an existing collector. Installation starts no services.

### Quick start

After installation, use Bash with your application's ROS environment. The last two commands need Docker Compose v2 on a private test host.

```bash
source /opt/ros/lyrical/setup.bash
roskva doctor
roskva preview
roskva dashboard up
roskva observe --local --no-logs
```

Open the printed link and check **Domain · visible nodes**. Press Ctrl+C to stop observation. Run `roskva dashboard stop` to pause Grafana.

## Installation

Use Ubuntu 26.04 on AMD64 or ARM64 with ROS 2 Lyrical. The native packages include the Rust agent. Choose one installation method. Use only a trusted build for your architecture.

### Check the work kit

If you have a work kit, verify its digest against an authenticated release manifest before extraction. Use a fresh directory with one matching kit. Check the contents and stop on any error. The enclosed checksums alone cannot authenticate the kit.

```bash
arch=$(dpkg --print-architecture)
unzip roskva-work-kit-*-linux-"$arch".zip -d roskva-kit &&
  cd roskva-kit &&
  sha256sum --check SHA256SUMS
```

For a separately verified Debian package or ZIP, start in its containing directory and set `arch=$(dpkg --print-architecture)`.

### Debian package

With the ROS Lyrical APT repository configured, review the proposed changes and install the package.

```bash
sudo apt install ./ros-lyrical-roskva-agent_*_"$arch".deb
```

### Portable ZIP

Use this option without administrator access. Install rclpy and ros2launch first. The PATH setting lasts for this shell.

```bash
unzip roskva-runtime-*-linux-"$arch".zip -d runtime &&
  export PATH="$PWD/runtime:$PATH"
```

### Python wheel

Use the matching verified Linux wheel with the ROS system interpreter. Start in a directory with just that wheel and with rclpy and ros2launch installed.

```bash
source /opt/ros/lyrical/setup.bash
/usr/bin/python3 -m venv --system-site-packages .venv-operator &&
  source .venv-operator/bin/activate &&
  python -m pip install --no-index ./roskva-*.whl
```

The standalone Cargo crate provides only the Rust agent. The following commands use the operator CLI.

## Preview discovery

Source ROS and any workspace overlays. Match the application's domain, middleware, discovery settings and security policy.

```bash
source /opt/ros/lyrical/setup.bash
roskva --version
roskva doctor
roskva preview
```

`doctor` checks the agent, ROS environment and Python callback profile. A profile mismatch still allows graph observation. `preview` briefly joins the domain without reading application topics or sending OTLP. Other participants can see its discovery traffic.

```text
ROS domain 42 · rmw_fastrtps_cpp
Discovering for 3s · no log collection or OTLP export
Nodes 12 · Publishers 34 · Subscriptions 28
```

If no nodes appear, compare with `ros2 node list` and retry with `roskva preview --seconds 10`.

### Select nodes, topics and ROS logs

Run `roskva preview --list` to see resolved node and topic names. For example, save this as `navigation.yaml` and replace the names with ones from your graph.

```yaml
version: 1
namespaces: {include: ["/robot1"]}
nodes: {include: ["/robot1/nav/planner_server", "/robot1/nav/**"]}
topics: {include: ["/robot1/scan", "/robot1/nav/plan"]}
logs: {enabled: false}
```

```bash
roskva config validate navigation.yaml
roskva preview --config navigation.yaml --seconds 5
```

Validation works without ROS. Preview shows selected names, publisher types, pending literal names and the planned log policy. A single star matches one path segment and a double star matches zero or more. Preview only runs discovery. During observation, selected node names leave the observer as metric labels. Use an exact name to track a node that might be absent at startup. A wildcard begins tracking a name when it first appears. Graph counts still cover the visible domain.

Logs default off in profiles. To allow warnings and errors from your navigation loggers, replace the `logs` entry with the following block. Verify the actual logger names first. ROS namespaces do not filter the shared log stream.

```yaml
logs:
  enabled: true
  min_severity: WARN
  loggers:
    include: ["robot1.nav.**"]
    exclude: ["robot1.nav.diagnostics.**"]
```

## Local Grafana

Check Docker Engine and Compose v2 with `docker info` and `docker compose version`. Allow room for five containers alongside ROS. Only this optional dashboard needs Docker during observation.

```bash
roskva dashboard up
```

The first start downloads pinned images for the collector, Grafana, Mimir, Loki and Tempo. The Compose project `roskva-pilot` uses loopback ports 3000 and 4318. Grafana allows anonymous local access. Other users on this host may see the data.

Wait for **Verified graph gauge, warning and dispatch span through Grafana**. The synthetic data appears under `lgtm-smoke`. Run `roskva dashboard check` to repeat the check.

## Observe a system

Run one observer per discovery scope. Choose a unique, non-sensitive name.

```bash
export ROSKVA_SCOPE=lab-pilot-01
roskva observe --local --no-logs
```

Look for `graph_available` and select `lab-pilot-01` in [ROS 2 observation](http://127.0.0.1:3000/d/ros2-observation). Compare **Domain · visible nodes** with the preview. Check the time range because stopped sessions can still appear. The underlying metric is `ros2.graph.nodes` with resource attribute `ros2.scope`.

Press Ctrl+C to stop observation. The application continues. To inspect an approved topic, replace `/scan` and start again.

```bash
roskva observe --local --no-logs --topic /scan
```

Check for full coverage and an increasing `received` count. Topic metrics include names, counts and timing. Payloads stay out of these metrics. Subscribing can increase network traffic.

To run the YAML selection above, stop the current observer and use one profile in place of `--topic`.

```bash
roskva observe --local --config navigation.yaml
```

Open the observer's printed link to **Roskva · ROS 2 observation**. Check the scope and last 15 minutes. **Observer data** and **Last poll age** describe a profiled run at the end of that range. With no profile, start at the domain totals. Restart observation to apply YAML edits. The dashboard filters only change the view.

### Check a selected node

A planner can disappear while **Domain · visible nodes** stays constant. Select **Namespace** `/robot1` to see only its nodes and topics. In **Selected nodes**, click `/robot1/nav/planner_server` to focus **Node presence**. Check the instance count and last sighting. Multiple instances share one name. A dash means there is no measurement. Choose **All** under **Node** to restore the other rows. Reload the page for newly discovered options or enter a full name directly.

| State | Meaning |
|---|---|
| Waiting | The exact name has never appeared in this observer session. |
| Visible | One or more graph entries have this name. A returning name is visible again. |
| Pending | The first successful poll without a previously seen name. |
| Missing | At least two successive valid polls could not find the name. |
| Unknown | Discovery failed. Wait for new evidence. |
| Stale | Three poll intervals elapsed without an update. Check the observer and its connection. |

At the default interval, nine seconds without a poll makes the data stale. **Missing nodes** then shows no current rows. A missing node indicates loss of discovery visibility. Its process could still be running. With local producer credentials, `roskva-agent status` also shows `observation.nodes`.

### Compare topics and logs

Drag across a transition on the timeline to zoom the whole dashboard. Compare **Topic coverage**, **Last receipt age** and **Matched and visible publishers** for `/robot1/nav/plan` and `/robot1/scan`. If scan receipts continue, check whether plan publishers disappeared or the topic went quiet. **Received messages per second** and **Receipt gap p95** need multiple samples. A quiet planner can be normal between requests.

The example profile starts with **Logs disabled**. For an approved run with logs enabled, check the **Forwarding severity floor**. Enter a full logger such as `robot1.nav.controller_server` in **Logger** and press Enter. Select **WARN**, **ERROR** and **FATAL** together for warnings and above. **No matching logs received** means the stored lines in this window did not match. Lowering severity in Grafana cannot recover filtered messages. Logger names are independent of node names. **Log decisions in range** shows observer-wide counter increases and needs a baseline.

**Data boundary** — Without a profile, omitting `--no-logs` exports visible `/rosout` bodies, logger names and source locations, even with a single selected topic. With a profile, the observer receives the shared stream only if enabled and filters by logger and severity before forwarding. `--no-logs` always disables this reader.

**Local routing** — `--local` ignores inherited OTLP destinations and credentials and targets 127.0.0.1:4318. ROS discovery still uses the configured network.

## Callback tracing

Stop the preceding observer. For a controlled test launch, use your real package and launch filename. This starts the application. Do not run a second copy of an existing system.

```bash
roskva doctor --launch
roskva run --local --no-logs -- ros2 launch my_robot bringup.launch.py
```

Eligible Python processes with exact runtime matches emit callback spans. C++ dispatch capture requires a separate matched companion. Default mode can continue without capture if the agent fails to start. Add `--strict` before the separator to require agent startup and a matching Python profile. Confirm actual spans in your backend.

During managed launch, a failed agent or observer is restarted with the same local credentials. The application keeps running. Check stderr for collection gaps and confirm fresh spans after recovery. A new agent session resets counters and service correlation. A port conflict with an existing agent prevents managed startup even if the token matches. Use a free port or run the observer separately.

**Ctrl+C in managed launch stops the launched application too.** To revert, use your normal `ros2 launch` command. The standalone `observe` command remains the simplest choice for a running robot.

## Existing OTLP collector

Skip the local dashboard and omit `--local` for this path. Use an approved OTLP/HTTP protobuf base URL and replace the example. The agent inserts each signal path before any query string. Per-signal endpoint variables supply complete URLs and take precedence. A successful receiver returns HTTP 200 and `Content-Type: application/x-protobuf`. A plain HTTP 204 leaves delivery unconfirmed. Use your team's secret injection for `OTEL_EXPORTER_OTLP_HEADERS`. Set `OTEL_EXPORTER_OTLP_CERTIFICATE` to a trusted PEM CA file when needed.

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=https://collector.example.com:4318
roskva test-export
```

The test sends synthetic metrics, a log and a trace under `roskva-check`. Use `roskva test-export --metrics-only` if only metrics are permitted. “Collector acknowledged the test” confirms receiver acceptance. Check storage in your backend using the printed scope and marker before starting `roskva observe --no-logs` with your real data.

## Local documentation

Open `GETTING_STARTED.html` from the work kit, run `roskva guide` in a terminal or use `roskva docs` to serve this guide at [localhost](http://127.0.0.1:8765/). Press Ctrl+C to stop the server.

## Command reference

Run `roskva --help` for commands. Use `roskva observe --help` for topic and service selection or `roskva run --help` for launch options.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Command missing | Run `command -v roskva`. For the ZIP, restore PATH using the absolute runtime directory in each new shell. |
| Wrong architecture, libc or ROS dependencies | Check Ubuntu version, `dpkg --print-architecture` and the Lyrical apt source. Avoid forcing dependencies. |
| ROS unavailable | Open a clean Bash shell and source the ROS installation and workspace. Check the Python interpreter shown by `doctor`. |
| Preview empty | Compare `ROS_DOMAIN_ID`, middleware, discovery range and ROS permissions with the application. Try `ros2 node list` in the same shell. |
| Agent fails to start | Check exporter configuration and whether another session uses loopback port 43190. For a separate domain choose a free port with `export ROSKVA_PORT=43191`. |
| Dashboard fails to start | Check Docker access, image downloads and port conflicts. Inspect the stack with `docker ps`. If the containers are starting, retry `roskva dashboard check`. |
| Export check fails | Check the HTTP receiver, enabled signal paths, TLS trust and credentials. For local Grafana, wait for startup and retry. |
| Acknowledged but no dashboard data | Check the scope, time range, collector routing, backend retention and logged export errors. |
| Topic has zero receipts | Check publisher activity, interface packages, QoS and reader permissions. A visible writer may be unmatched. |

## Upgrades and removal

Stop observation first. Use `roskva dashboard stop` to pause the stack or `roskva dashboard down` to remove its temporary data. Images remain cached.

Keep the previous kit for rollback. Verify and install the new package as a unit, then repeat discovery and export checks. For separate components, upgrade the agent first. For a ZIP or wheel, use a new directory or virtual environment and switch back if checks fail.

Remove the Debian package with `sudo apt remove ros-lyrical-roskva-agent`. For a ZIP, close the shell and remove the extracted directory. For a wheel, run `python -m pip uninstall roskva` inside its virtual environment. Uninstalling leaves previously exported records in the backend.
