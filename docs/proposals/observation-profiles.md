# Observation profiles for ROS 2

**Implementation proposal · v1** · [Example profile](navigation.yaml) · [Current observer](../ros.md) · [Current dashboard](../dashboard.md)

A robotics engineer sharing a domain with two robots wants to investigate navigation on robot 1. They need to see when the planner disappears, whether velocity commands still arrive, and which warnings preceded the event. They want to check exactly what will leave the observer before collecting anything.

The [M1–M4 contracts](../observation-profiles.md) cover validation, discovery, live topic selection, ROS log filtering, per-node telemetry and the [Grafana workflow](../dashboard.md#investigate-a-missing-planner). The [M5 rehearsal](../observation-profiles.md#rehearsal-acceptance) exercises the installed packages on both Linux architectures. The walkthrough uses a fictional namespaced robot. The bundled Nav2 pilot uses root-level names and runs separately.

## What the operator does

### 1. Choose the data

Save [navigation.yaml](navigation.yaml) alongside the robot's launch configuration. Use a stable scope for the monitored system. Keep credentials, destinations and ROS domain settings outside the file.

```yaml
version: 1
namespaces:
  include: ["/robot1"]
  exclude: ["/robot1/debug"]
nodes:
  include:
    - "/robot1/nav/**"
    - "/robot1/lidar"
topics:
  include:
    - "/robot1/scan"
    - "/robot1/nav/plan"
    - "/robot1/nav/cmd_vel"
  exclude: ["/robot1/**/debug/**"]
logs:
  enabled: true
  min_severity: WARN
  loggers:
    include: ["robot1.nav.**"]
    exclude: ["robot1.nav.diagnostics.**"]
```

The namespace limits which node and topic names qualify. Nodes control presence tracking. Topics create real subscriptions. The logger list separately controls which messages may be forwarded. Selecting a camera node alone never subscribes to its images.

### 2. Check the profile before subscribing

```bash
source /opt/ros/lyrical/setup.bash
export ROSKVA_SCOPE=lab-robot1
roskva config validate navigation.yaml
roskva preview --config navigation.yaml --seconds 5
```

Validation works offline. Preview joins ROS discovery only. It uses the same selector as observation and prints a local report without subscribing to application topics or /rosout, starting an agent or exporting telemetry. Example output follows.

```text
lab-robot1    domain 42    discovery only
Visible domain       24 nodes     68 publishers    52 subscriptions
Selected nodes        3 visible
  /robot1/lidar       /robot1/nav/planner_server    /robot1/nav/controller_server
Selected topics       2 visible    1 waiting
  /robot1/scan          sensor_msgs/msg/LaserScan     1 publisher
  /robot1/nav/plan      nav_msgs/msg/Path             1 publisher
  /robot1/nav/cmd_vel   waiting for publisher
ROS logs              WARN and above    robot1.nav.**    except robot1.nav.diagnostics.**
                      Reads shared /rosout. Logger names cannot be verified by discovery.
Export                none
```

Show unresolved patterns, blocked matches, reader limits and type conflicts. Offer a local verbose explanation for each selection. Never claim that discovery proves QoS matching, read access, log availability or recent message delivery. A waiting topic is allowed so bringup order is flexible. Preview is a snapshot. Matching names can join later.

### 3. Observe and investigate

```bash
roskva dashboard up
roskva observe --local --config navigation.yaml
```

Print the effective scope, destination, active filters, reader counts and the existing local dashboard URL with the scope selected. Link to the live scope, separate from the dashboard startup smoke test. Print reader changes as they occur. Restart observation to apply edits in v1. Ctrl+C stops observation while the workload keeps running. Use `roskva dashboard stop` to pause the local stack.

### 4. Read Grafana

Extend **Roskva · ROS 2 observation**. Keep its UID, existing scope links and unprofiled dashboard usable. Open on the selected scope and last 15 minutes. The following mockup shows a later moment in the same run.

```text
Observation scope [lab-robot1]   Namespace [/robot1]   Time [Last 15 minutes]
Observer data 2 s old            Graph available        1 selected node missing

DOMAIN CONTEXT · all visible participants
23 nodes                 65 publishers               50 subscriptions

SELECTED NODES                                     Last seen    State
/robot1/lidar                                      10:32:06     Visible
/robot1/nav/controller_server                      10:32:06     Visible
/robot1/nav/planner_server                         10:31:57     Missing
                                                     10:31:54   10:32:06
Planner presence timeline                            ██████░░░░░░

SELECTED TOPICS                     Matched / visible   Last receipt   Rate
/robot1/scan                               1 / 1            0.1 s      10 Hz
/robot1/nav/cmd_vel                        1 / 1            0.2 s       5 Hz
/robot1/nav/plan                           0 / 0              9 s         —

ROS LOGS      Logger [All collected]     Severity [WARN and above]
10:31:59   WARN   robot1.nav.controller_server   Waiting for a new plan
```

Click the missing planner to focus its state timeline. Drag across the transition to zoom all panels to the same interval. Compare /plan publisher presence, /cmd_vel receipts and the warning. This narrows the investigation to planner visibility and plan delivery. Discovery alone cannot prove a crash. A quiet event-driven plan topic may be normal.

| Control | Affects | Always visible |
|---|---|---|
| Scope and time | All panels | Last successful observation and gaps |
| Namespace | Selected nodes and topics by resolved path | Domain totals and independent ROS logs |
| Node | Presence table and timeline | Topics and logs remain available for comparison |
| Topic | Coverage, recent receipts, rate and gap panels | Node history |
| Logger and severity | Already forwarded ROS logs | Log enablement, severity floor and filtered counts |

Dashboard filters only narrow stored data. Show “Logs disabled”, “No matching logs received” and “Observer data stale” separately. Explain that lowering the Grafana severity cannot recover discarded messages. Preserve the current timer panels for instrumented runs. Selecting a node does not activate callback tracing.

## Selection contract

| Rule | Proposed v1 behavior |
|---|---|
| Namespaces | Absolute literal subtree roots. /robot1 includes /robot1/nav and excludes /robot10 by segment boundary. Default root is /. Apply to the parent namespace of the resolved node or topic. |
| Nodes and topics | Separate allowlists of absolute ROS names. Omitted or empty lists select none. Multiple includes form a union. Match resolved graph names and deduplicate before subscribing. |
| Patterns | A whole segment * matches one segment. ** matches zero or more. Use slash for ROS names and dot for logger names. Match the entire string, case sensitively. Reject regex, partial globs and malformed names. Quote patterns in YAML. |
| Precedence | Namespace includes AND signal includes, then any applicable exclusion wins. Warn on shadowed literal selections. Reject trailing separators except root. |
| Graph totals | Existing domain aggregates always retain their meaning. Label them explicitly in preview and Grafana. Do not export names of unselected nodes or topics. |
| Topic ownership | Match topic names independently of publishers. A shared topic can include writers from other namespaces. No implicit expansion from a node to its published or subscribed topics. |
| Special topics | Wildcards skip hidden names, /rosout, /parameter_events and service event topics. Require explicit opt-in for hidden names and /parameter_events. Reserve /rosout and service events for their dedicated readers. |
| Logs | Off by default in profiles. Enabling requires an explicit logger allowlist and severity floor. Use ["**"] to opt into all logger names. Accept DEBUG, INFO, WARN, ERROR, FATAL. Reject unknown severities in configuration. Drop unclassifiable records with a bounded diagnostic. |
| Compatibility | Without a profile retain current defaults, including automatic logs. With a profile allow --no-logs as a hard override. Reject conflicting topic flags. Keep transport, clock, interval, QoS and explicit service flags available and show them in the effective plan. |
| Change handling | Validate once before starting any telemetry child. Reuse the validated snapshot across supervisor restarts. Invalid files fail closed with the key, location and suggested fix. Never fall back to unfiltered observation. |

**Privacy boundary.** ROS logger names can be arbitrary. A logger prefix is a naming convention, not proof of node ownership. Filter inside the observer before record creation, IPC, diagnostics or export. The shared /rosout subscription still receives messages. Preserve source locations and timestamps for accepted logs. Explain this in preview. Keep existing SROS2 permissions authoritative and use separate ROS domains or access policies for isolation.

**Resource boundary.** Propose initial caps of 64 named nodes and 16 topic readers per observer, configurable downward. Confirm against the agent series budget and measured loads before release. Bound distinct names over a rolling window as well as concurrent readers. Reject over-budget initial plans before subscribing. At runtime retain admitted readers, defer excess matches, show degraded coverage and retry on reconciliation. A single high-bandwidth topic can still be costly. Warn on broad patterns and show the expanded list. Never silently truncate.

## Implementation backlog

| Priority | Work item | Acceptance criterion |
|---|---|---|
| P0.1 | YAML schema, example, validation and CLI compatibility | Offline validation catches typos and conflicting flags. Legacy commands produce unchanged results. |
| P0.2 | Shared selector and discovery preview | A two-robot fixture proves namespace boundaries, exclusions, remaps and unmatched names. Preview creates no application readers or OTLP traffic. |
| P0.3 | Dynamic topic readers and coverage | Late publishers appear, duplicate matches create one reader, removed matches release resources and incompatible QoS remains visible. |
| P0.4 | ROS log filtering | Only permitted logger names and severities reach IPC. A rejected sentinel body appears nowhere in captured telemetry or diagnostics. |
| P0.5 | Per-node presence and history | A selected node disappears and returns while domain totals stay constant. Duplicate names, discovery gaps and observer shutdown show distinct states. |
| P0.6 | Grafana workflow and release tests | Operator identifies the missing node, compares receipts and finds the warning using one scoped URL. Old dashboard links and the stock Nav2 pilot still pass. |
| P1 | Interactive discovery and profile generation | Pick graph entries, save a reviewable profile and reproduce the same preview from disk. |
| P1 | Expected rates, stale-data rules and alerts | Declare frequency or silence thresholds per topic. Suppress misleading alerts during observer outages and for unconfigured event-driven topics. |
| P1 | Publisher relationships and reusable launch profiles | Show graph associations with shared-writer caveats. Reuse selections under managed launch without silently enabling instrumentation. |
| P2 | Process resource correlation | Associate CPU and memory only with demonstrable process identity, including composed nodes. |
| P2 | Action-level observability | Follow Nav2 goal acceptance, feedback, cancellation and completion where correlation is supported. |

### Delivery sequence and engineering handoffs

1. **Profile to preview.** Add a strict versioned schema and safe, size-limited YAML loader. Reject duplicate keys, custom tags, aliases, unknown fields and unsupported versions. Declare and test the parser dependency for Debian, ZIP and wheel installs. Wire `roskva_cli/main.py`, `roskva_cli/launch.py` and `adapters/observer/preview.py` to one resolver. Extend `adapters/observer/core.py` to return a bounded selected inventory alongside the existing counts. Test the example as a fixture. Ship a useful dry run before changing export.
2. **Preview to live collection.** Reconcile at the existing three-second default in `adapters/observer/__main__.py`. Reuse existing remap, type, security and QoS checks. Keep literal requests pending through publisher loss. Release wildcard readers after two valid absent polls, reset gap history on rebind and avoid churn on graph errors. Apply the logger policy before `log_record`. Keep aggregate accepted and rejected counts free of message text and excluded names.
3. **Presence to telemetry.** Extend the local protocol fixtures and Rust input, telemetry and status handling together. Detect incompatible agents before enabling profiles. Emit a bounded per-name visible instance count, last-seen timestamp and observation freshness. Include the poll interval, graph availability, presence state and last topic receipt time so the dashboard can distinguish waiting, missing and stale readings. Preserve existing `ros2.graph.*` semantics. Send log enablement, severity floor and filter counts without raw rules. Keep logger names in log metadata, never metric or Loki stream labels. Document limits, metric names and units in the signal contract before freezing queries.
4. **Telemetry to Grafana.** Update `deployment/grafana/dashboards/ros2.json`, provisioning and dashboard tests. Derive namespace from fully qualified names where possible. Escape variable values and constrain queries by scope. Use range data for history and freshness checks for current state. Check Mimir and Loki results through Grafana and visually verify empty, partial and stale states. Update the operator guide, offline guide and packaging inventory.
5. **Release rehearsal.** Run focused selector, protocol and dashboard tests, then portable verification and smoke tests. On Lyrical run the two-robot fixture across supported middleware, exercise denied readers and churn, compare bandwidth and memory against explicit-topic observation, and repeat installed-package checks on both Linux architectures. Preserve existing acceptance thresholds.

### Presence state machine

Use fully qualified names within scope. Display instance counts for duplicate names. Do not assign a process identity or infer lifecycle activation. A selected literal never seen is **Waiting**. A successful discovery gives **Visible**. After one valid absence show **Pending** and after two consecutive valid absences show **Missing**. At the default interval detection usually takes about 3–6 seconds after graph removal. A failed snapshot resets the absence streak and shows **Unknown**. If updates stop, mark the observer **Stale** after three poll intervals and suppress current missing claims. Retain previously observed wildcard names for a bounded grace period, proposed at five minutes, then retire current rows while preserving recorded history. A returning name becomes visible again. Do not label it a verified restart.

### End-to-end acceptance story

Start two synthetic robots in one disposable domain. Publish identical topic suffixes and distinguishable log sentinels under /robot1 and /robot10. Run the sample profile. Confirm that only robot 1's selected names and allowed warnings leave the observer. Replace the selected planner with an unrelated node so aggregate node count stays constant. Verify the presence transition, publisher loss, continued scan receipts and warning in Grafana. Restore the planner, stop the observer and verify recovery followed by stale data. Separately rerun the unmodified Nav2 pilot to protect the existing timer demo and its INFO-level verification log.

**First implementation milestone** covers P0.1 and P0.2. An engineer should be able to answer “What will Roskva collect on this robot?” before enabling a single subscription.
