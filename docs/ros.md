# ROS observation and launch

Start with the [operator guide](../GETTING_STARTED.md). Run one observer per discovery scope. Use the same Lyrical interpreter, middleware, workspace overlays, domain and security settings as the application.

## Observation

For a running system, `roskva preview` checks discovery without exporting data. To collect graph counts and receipts for one approved topic, start the local dashboard and run the following.

```bash
roskva observe --local --no-logs --topic /scan
```

The [observer](../adapters/observer/__main__.py) polls the graph every three seconds by default. Check stderr for `observer_config`, `topic_coverage` and `service_reader_match`.

| Signal | Interpretation |
|---|---|
| Graph | Counts exclude the observer. A remap that prevents an accurate count can produce `graph_unavailable`. |
| Topic | Compare visible writers, matched writers and fresh receipts. The default reader uses best effort and volatile durability. `--topic-qos reliable` can exclude best-effort writers. Exported metrics describe receipts and gaps without payloads. |
| Service | Enable client introspection. A matched writer alone cannot confirm a call. Events sent before the reader matches can be lost. |
| Logs | Without a profile or `--no-logs`, the observer exports visible `/rosout` bodies, logger names and locations. Receipt time remains distinct from the source stamp. |

Selections use resolved names. Preserve the `/_service_event` suffix when remapping event topics. Name-only selections wait for type discovery. Install the relevant ROS interfaces for typed selections. Declare `--unix-service` only for verified continuous Unix time. Use `--simulated-service` or `--simulated-logs` for simulated clocks. See the [signal contract](technical-specification.md).

### Live observation profiles

Use `roskva preview --config navigation.yaml` and then `roskva observe --local --config navigation.yaml`. The [profile contract](observation-profiles.md) defines the syntax, admission limits and recovery behavior. Graph counts cover the visible domain. Only selected topics receive application readers. Selected node names appear in [presence metrics and authenticated status](observation-profiles.md#m3-node-presence-and-freshness). A node selector alone creates no topic subscriptions. An enabled log policy filters the shared /rosout stream by logger and severity before record creation. Profiles default to logs off and `--no-logs` takes precedence. Check `profile_admission` for deferred matches. Restart to apply edits.

## Managed launch

Use a free test domain and trusted workloads. The following example starts the [wheel fixture](../examples/wheel-controller/wheel.launch.py) from the source tree with the installed CLI, `ros-lyrical-example-interfaces` and a running local dashboard.

```bash
source /opt/ros/lyrical/setup.bash
export ROS_DOMAIN_ID=92 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
roskva doctor --launch --strict
roskva run --local --no-logs --strict --topic /test/ticks -- ros2 launch examples/wheel-controller/wheel.launch.py namespace:=/test
```

The agent holds exporter credentials. Children inherit a local producer token. A launch prefix selects eligible Python scripts and modules. Explicit node prefixes take precedence. Shell wrappers and arbitrary native executables need separate checks.

- **Python** — Each selected interpreter checks its own rclpy fingerprint. The [provider](../adapters/rclpy/provider.py) times callable invocation. Strict mode refuses a mismatch before that application starts. Default mode can run without capture.
- **C++** — Pass `--companion DIR` before the separator for a matching stock component container. The [companion](../native/README.md) measures executor dispatch, including cases that skip the callable.
- **Deadlines** — Set `--timer-deadline-ms` only if a single release-to-finish budget applies to the eligible timers. Check actual spans and [timer metrics](dashboard.md#timer-measurements).
- **Recovery** — A telemetry failure can leave a gap. The supervisor restarts failed telemetry children without relaunching the workload. Ctrl+C stops the managed application too. To roll back, use its original launch command.

For an individual node, start the agent separately and share its local token and port. From the checkout, use `python3 launch/roskva.py run --strict path/to/node.py` or `run --strict --module package.module`. See [callback qualification](../qualification/callbacks.md).

## Client service events

The experimental Linux client shim requires a matching qualification build, a separately running agent and enabled client metadata introspection. Assign each service to one capture path per agent. In an extracted kit, use the service's resolved name and the trusted observer identity.

```bash
python3 launch/roskva.py run --strict \
  --client-unix-service /robot/add \
  --client-observer-enclave /telemetry/observer \
  /opt/robot/bin/existing_client
```

On an unsecured domain, omit the enclave flag. Under SROS2 Enforce, the launcher verifies the file-backed identity, governance and signed grant. Unsupported policies and empty permitted selections fail preflight. The shim checks the domain, resolved service and event topic and expires access at the grant or credential deadline. Keep the identity under operator control. Run the original client command to remove the shim.
