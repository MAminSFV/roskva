# Observation profiles v1 · discovery and live collection

Use one YAML profile to preview selections, track node presence and collect topic metrics and filtered ROS logs. Live graph metrics still describe the full visible domain. See the [roadmap](proposals/observation-profiles.md) for later milestones.

## Operator workflow

Build with `just build` and use `./roskva` from this checkout, or use a matching installed operator package. Start with [navigation.yaml](proposals/navigation.yaml). The first command works without ROS, a running agent, Docker or a collector.

```bash
./roskva config validate docs/proposals/navigation.yaml
source /opt/ros/lyrical/setup.bash
./roskva preview --list
./roskva preview --config docs/proposals/navigation.yaml --seconds 5
```

List mode shows visible nodes and topic writer types. Profile preview shows aggregate domain counts, selected names, duplicate node instances, publisher types, waiting literals, warnings and the planned log policy. A reader with no visible publisher is waiting. Multiple types on a name need investigation. Discovery cannot establish QoS compatibility, read permission, delivery, logger identity or freshness. It creates a temporary participant visible to others. No application or /rosout reader is created and no telemetry is exported.

## Normative M1 contract

| ID | Requirement |
|---|---|
| P01 | Accept a single UTF-8 YAML mapping of at most 65,536 bytes with required integer `version: 1`. Reject duplicate or unknown keys, scalar coercion of version and booleans, tags, anchors, aliases, merge keys, extra documents and malformed structures. Fail before joining ROS. |
| P02 | Optional `namespaces`, `nodes`, `topics` and `logs.loggers` mappings accept only `include` and `exclude` sequences of patterns. Missing lists are empty except omitted namespace includes default to ["/"]. Explicit [] selects none. Limit the document to 128 selectors of at most 256 bytes and 32 segments each. |
| P03 | Namespace selectors are absolute literal subtree roots. Test the resolved entity's **parent** namespace on segment boundaries. Union the includes for each rule set, intersect namespace and entity matches, then apply exclusions. Node selection has no effect on topics or logs. Never infer ownership from a shared topic. |
| P04 | Use absolute ROS names with ASCII identifier segments. A whole-segment `*` matches exactly one segment and `**` matches zero or more. Match the complete path case sensitively. Quote wildcards in YAML. No regex, partial globs, relative names or trailing slash except root namespace. Reserve /rosout and service event suffix /_service_event. Skip hidden topics and /parameter_events unless selected literally. |
| P05 | Logs default off. A logs mapping requires `enabled: true` or `enabled: false`. Enabling requires a nonempty logger include list and explicit `min_severity` from DEBUG, INFO, WARN, ERROR, FATAL. Logger patterns use dot-separated ASCII letters, digits, hyphens, underscores or whole-segment wildcards independently of ROS paths. Quote numeric logger names and YAML keywords. Preview shows these rules, never reads the shared log stream and cannot prove that a logger belongs to a selected node. |
| P06 | Interpret resolved graph names once, omit the observer, group duplicates by name, keep one type per writer and make results deterministic. Include unmatched eligible literals with zero instances or publishers. Warn about shadowed literals, unmatched wildcard includes and incompatible publisher types. Reject plans exceeding 64 distinct selected node names or 16 topic names including waiting literals. Never silently sample. |
| P07 | Validation and preview must not start telemetry workers, load exporter settings or create application subscriptions. Read the profile once and use the same content for both checks. A failed check returns nonzero with an actionable diagnostic. Existing unprofiled commands retain their defaults. |

### Rust boundary

The installed agent binary also serves as a short-lived, local profile engine. Both commands exit before transport initialization. Rust owns the schema, YAML event decoding, matching, admission, warnings and structured output. Python adapts ROS discovery, handles file and subprocess I/O and formats the terminal report. No Python YAML parser or second matching implementation is needed.

* `roskva-agent profile validate < FILE` reads YAML from stdin. Output includes `limits`, `logs`, `warnings` and eligible literal reservations in `nodes` and `topics`.
* `roskva-agent profile preview` reads a JSON object from stdin, up to 4 MiB, with the same YAML string and one discovery snapshot. It resolves selected `nodes` (instance counts) and `topics` (writer type lists) to the report. Limit snapshots to 4,096 node entries and 4,096 topic names with absolute names up to 1,024 bytes each. The input is private local IPC. It is separate from the telemetry protocol.

```json
{"yaml":"version: 1\nnodes: {include: [/robot1/lidar]}","graph":{"nodes":["/robot1/lidar"],"topics":{}}}
```

### Acceptance gates

1. `cargo test --locked profile` checks P01–P06 in the standalone Rust crate. Boundary tests must include the last accepted and first rejected values, plus invalid syntax and pathological globs.
2. `just verify` checks the real CLI and Rust executable with a deterministic graph fixture, ordinary unprofiled behavior, fail-closed errors and the no-reader contract. `just smoke` checks the unpacked runtime outside this checkout. The example must validate there without ROS.
3. On a private Lyrical host with the new package installed, source ROS, choose a disposable domain with no bridges and run `python3 qualification/profile_preview.py --domain 91 --roskva "$(command -v roskva)"`. Require the unfiltered control, the filtered two-robot run and zero observed fixture or /rosout readers from the preview. A loopback collector witness on the configured endpoint must see no connections. The CLI strips exporter credentials and routes before discovery. The witness only covers that endpoint. Graph polling can miss short-lived readers, so also require the portable no-reader test. Record CPU, ROS distribution, middleware, package digest, command and result. Repeat for each supported target before release. An unavailable environment is an outstanding check.

## M2 live collection contract

First check the preview, including the logger rules. Then start the dashboard and observer on a private test host.

```bash
./roskva dashboard up
export ROSKVA_SCOPE=robot1-navigation
./roskva observe --local --config docs/proposals/navigation.yaml
```

Use the printed scope link. Compare **Matched and visible publishers**, **Topic coverage**, **Received messages per second** and **ROS logs**. The **Collection events per second** panel shows rates by reason once enough samples arrive. A short run can have counts before the rate changes. A selected literal can wait for discovery. A matched reader and recent receipts give stronger evidence than discovery alone. Topic subscriptions consume bandwidth even though the observer discards payloads. Loggers can use arbitrary names. A shared /rosout subscription receives other participants' logs before filtering. Logger patterns cannot establish node identity or isolate a security domain.

### Acceptance criteria

| ID | Scenario and required outcome |
|---|---|
| L01 | `observe --config FILE` accepts one file. Validate the same immutable snapshot before starting telemetry, regardless of the caller's working directory. Duplicate files, conflicting --topic flags, a bad profile or missing native support fail closed. Preserve explicit services, log clock, QoS, interval, scope and local routing. Editing a running profile has no effect until restart. |
| L02 | Use the preview selection semantics on resolved graph names. Reject an over-budget first snapshot before creating data or log subscriptions. One reader per admitted name, including overlapping wildcard and literal patterns. Never add readers from nodes alone. Late publishers cause binding on a subsequent successful poll. |
| L03 | A literal stays reserved after disappearance. Retire a wildcard-only reader after two valid snapshots with no external endpoints. The observer's own subscription cannot keep it alive. Missing graph information cannot trigger removal. A type conflict suspends the binding. Type changes and recreation reset gap history. Stale callbacks cannot report under a replacement reader. |
| L04 | Reserve at most 16 simultaneous topic names, including waiting names, and 64 distinct names per observer lifetime. This also bounds any five-minute window and protects cumulative metric series that never expire. Keep admitted names under pressure. Defer excess names in deterministic order, report the number locally, signal degraded collection and retry. Stop and restart observation to reset the lifetime budget. |
| L05 | Preserve SROS2 checks for new readers. Never create a reader on a remapped name outside selection. Denied bindings must not produce topic labels or disclose denied names in diagnostics. The existing --service options retain their dedicated event path. |
| L06 | Logs default off for profiles. With enabled logs, subscribe to /rosout only after the initial plan passes. --no-logs suppresses it unconditionally. Match whole dotted logger names independently of ROS namespaces. Require the configured severity floor, an include and no exclusion. Unknown severities, unusable names and policy failures never pass. Unprofiled observation retains its existing log default. |
| L07 | Rejected logs never enter record construction, sender IPC, diagnostics or export. Accepted records retain body, logger, severity, location, original and observed times with clock provenance. Report aggregate decision counts with fixed reasons, no logger dimensions. Decision counts measure admission, not delivery. |
| L08 | Preserve existing callback, service, transport and Nav2 tests. Verify the native library is available in relocated builds. Hot reload, workload instrumentation and remote configuration are outside this contract. |


### Operating limits and failure handling

The supervisor reads the file once. It validates the bytes and checks the native library before starting telemetry. A private file descriptor carries those same bytes to the observer. The observer waits up to one second for initial discovery, then polls every three seconds by default. Only a complete first snapshot can start collection. A later incomplete, invalid or oversized snapshot reports `graph_unavailable` and preserves the current topic readers and their retirement counters. A failed poll resets node absence evidence. The graph size limits in P06 and the Rust boundary apply to each poll. The 64-node selection limit applies to initial admission and later polls.

A selected topic must fit the agent's 256-byte label limit. Wildcard matches over this limit fail the first plan and are deferred on later polls. Only a single distinct `package/msg/Type` publisher interface permits a new reader. Unsupported interface names are deferred. Install missing message packages in the observer environment. A failed removal stops the session so two readers cannot report the same name.

The local `profile_admission` event reports selected and deferred counts. Check `ros2.collection.events` by `reason` in Grafana. Admission transitions use `profile_deferred` and `profile_available`. The observer batches log decisions each poll and on orderly shutdown. `profile_log_accepted` counts admitted records and `profile_log_filtered` counts rejections. `profile_log_unclassified` is a subset of rejections, including unknown severity, empty logger segments, control characters or names exceeding 1,024 UTF-8 bytes. Never add this subset to the total. Authenticated `roskva-agent status` includes nonzero profile counters under `collection_events`. Counters can be lost during transport failure. Recheck actual exported logs when verifying delivery.

### Live acceptance

| Gate | Evidence required |
|---|---|
| L01, L08 | `just verify` exercises config errors, installed CLI, supervisor, launch regressions and a staged observer with synthetic ROS endpoints and actual OTLP decoding. `just smoke` checks a relocated installation including native policy evaluation. |
| L02–L05 | Rust tests cover shared name resolution, initial and lifetime budgets, deterministic deferral and recovery. Observer tests verify actual adapter calls, remap and SROS2 denials, stale callbacks, unavailable graphs, type replacement and failure to retire a reader. |
| L06–L07 | Test the severity boundary, nested logger exclusions and invalid metadata. Rejected test objects omit the body and source fields. Check fixed counters, accepted timestamps and source fields, and the absence of rejected markers from output. |
| L01–L08 on Lyrical | Run the two-robot fixture below against the installed CLI. Archive the package digest, CPU, ROS and middleware versions, command, both trial results and any failures. Repeat on each supported target. Portable tests cannot establish DDS behavior. |

On an isolated Lyrical host, choose an unused domain without bridges. Use a Python environment with rclpy, std_msgs, rcl_interfaces and the decoder from `qualification/test-requirements.txt`. Run from the checkout after installing the matching operator package.

```bash
source /opt/ros/lyrical/setup.bash
just qualify live --domain 91 --roskva "$(command -v roskva)"
```

Require two passing trials. Both must discover the graph, retain the original profile across a file edit and create exactly one late reader. With reliable QoS require unavailable coverage for a best-effort writer (0 of 1 matched), partial coverage when a reliable writer joins (1 of 2) and full coverage when the first leaves (1 of 1). Require one payload-free receipt and retirement of the reader. There must be no reader on the sibling or excluded topics. The override trial must have zero /rosout readers and logs. The enabled trial must admit exactly the expected WARN and ERROR records, count at least three filtered records and expose no rejected sentinel in diagnostics or loopback OTLP. Each observation has a 15-second deadline. Polling can miss brief endpoint changes, so also require the portable reader tests. Missing hardware, unavailable ROS or a skipped trial leaves this gate open.

## M3 node presence and freshness

A planner can disappear while another process joins, leaving the graph count unchanged. Track the fully qualified name of the expected planner as a literal. Use a wildcard for additional names that need tracking only after discovery. Each selected name becomes a metric label. The [signal contract](technical-specification.md#presence-signals) defines the exact gauges and units.

```yaml
version: 1
namespaces: {include: ["/robot1"]}
nodes:
  include: ["/robot1/nav/planner_server", "/robot1/nav/**"]
  exclude: ["/robot1/nav/private/**"]
```

This example needs no application topic or log reader. At the default three-second interval, a previously visible planner missing on the next successful poll becomes pending. A second consecutive absence establishes missing, usually 3–6 seconds after the graph changes. Discovery convergence and export latency add to that time. A successful sighting immediately restores visible. These are graph observations. They cannot prove process death, lifecycle state, restart or readiness.

### Presence acceptance

| ID | Required outcome |
|---|---|
| N01 | Reuse preview namespace and node selectors on resolved graph names. Omit the observer and excluded names. Count duplicate entries under one name. Only selected names may reach the poll, OTLP and status. Existing domain totals continue to include unselected participants. |
| N02 | Reserve eligible literals even at zero instances. Report waiting until first sighting with no last-seen timestamp. Start tracking a wildcard only when matched. Selection alone must never add a topic or /rosout reader. |
| N03 | Report positive instances and update last seen on each valid sighting. One valid absence means pending, two mean missing. Keep the last sighting across absences. A later sighting restores visible and updates the count without asserting a restart. |
| N04 | A discovery error, incomplete snapshot or rejected graph reports unknown for every tracked name with no count. Preserve known last-seen evidence. Reset the absence streak. A valid empty graph is distinct and counts as an absence. |
| N05 | At age greater than or equal to three intervals, report stale with no count and clear graph availability. Agent status and OTLP use the same deadline. Other traffic and repeated exports cannot renew the poll. A prolonged observer stall resets the tracker’s absence streak on resumption. |
| N06 | Keep at most 64 names of up to 256 bytes including waiting and missing rows. Reject an excessive initial selection before subscribing. Keep existing rows under churn. Report deferred matches as a count, retry in lexical order and retire only wildcard rows after 300 seconds of continuous valid absence. A failed poll or a three-interval observation gap resets this grace period. |
| N07 | Validate the native ABI and require the matching capability in authenticated agent status before launching the profiled observer. Admit each complete poll atomically. Reject duplicate names, out-of-range values, contradictory states and extra fields. A rejected wire frame leaves the preceding snapshot to age. Preserve legacy replay and unprofiled observation. |
| N08 | A profile reports polling time and interval, discovery health, deferred count and effective log settings without exporting rules. Only a real topic receipt establishes or advances the receipt time. Verify both active and disabled log policies. |
| N09 | On the two-robot fixture replace the planner with an unrelated participant. Require four graph entries in all three stable phases, a visible → missing → visible planner, a continuously waiting literal, a visible wildcard match and no sibling, substitute or excluded node name in diagnostics, status or OTLP. Require a scan receipt and admitted warning while the planner is missing. |

### Freshness and retention

The Rust library uses monotonic time for absence streaks and retirement. Unix time identifies sightings. A host clock rollback clamps a retained sighting to the poll time. The agent accounts for the absolute producer-to-receiver clock difference once, then advances age monotonically. The agent’s last poll and the observer’s discovery history are separate. After a dropped frame the next complete poll restores the observer's view. Intermediate states can be shorter than the export period. Restarting the observer starts a new history.

Use one profiled observer per scope. A profile poll occupies a single bounded transport frame even at 64 maximum-length names. The agent keeps only the latest complete poll. It generates up to 199 additional gauge points per export, seven observer points and at most three per node. This separate bound prevents the general 512-series pool from dropping part of a node snapshot. Topic receipt gauges share the general pool. Unprofiled sessions allocate no node rows.

Authenticated `roskva-agent status` exposes `observation` when a poll has arrived. It requires the same producer token and port as the agent. A managed observer creates a private token automatically unless one is supplied. A fresh failed poll means discovery is unavailable. A stale poll means collection evidence has expired. If the agent has also stopped, compare the current time to the last recorded poll and treat missing freshness data as unavailable. Never alert on a missing node in either situation.

### Verification evidence

- **N01–N06** — Rust tests inject graph and clock changes without sleeps, including exact expiry boundaries and five-minute retirement. Adapter tests use the actual native library, synthetic endpoints and missing graph controls.
- **N05–N08** — `just verify` exercises the installed CLI path with synthetic ROS, checks compatibility refusals and inspects real authenticated status and decoded OTLP. Replay tests cover malformed, delayed and maximum-size polls. `just smoke` checks the relocated library and an unavailable graph. Both are required.
- **N09** — Run the [live Lyrical fixture](#live-acceptance) using the installed operator package. Keep independent graph, status and OTLP evidence for the same scope. Record both trials, package digest, CPU, middleware and ROS distribution. Run on AMD64 and Arm64. A skipped platform remains open. Dedicated Grafana panels and user-facing alert rules are separate work.

## M4 Grafana workflow

Keep the `ros2-observation` UID, `?var-scope=` links, the default last 15 minutes, five-second refresh and existing alert links. The [operator walkthrough](dashboard.md#investigate-a-missing-planner) uses one dashboard. Changing controls only queries data already stored. Collection, permissions, retention and alerts are independent of the view.

| Control | Applies to | Behavior |
|---|---|---|
| Observation scope and time | Every signal | Narrow to the selected scopes. A zoom changes the range end for current cards as well as the historical plots. Use one observer per scope for investigations. |
| Namespace | Selected nodes and topics | Match a complete resolved parent path segment. `/robot1` includes descendants and excludes `/robot10`. All includes root names. Pick a top-level or immediate parent from history or enter another intermediate parent without a trailing slash. |
| Node | Missing count, node table and presence timeline | Click a table name to focus one fully qualified name. Preserve the time range and all other selections. Return to All to restore siblings. |
| Topic | Coverage, receipt age, publishers, rate and gap | Select independently of nodes. A shared topic may have publishers outside the selected subtree. |
| Logger and severity | Matching log count and log lines | Select exact logger names and individual levels. All includes unclassified legacy records. The forwarding floor and decision counters stay scope-wide. |

### Dashboard acceptance

| ID | Exercise | Pass condition |
|---|---|---|
| G01 | Load the packaged dashboard from an observer link and an unprofiled Nav2 link. | Scope, time, UID, timer plots, measured spans, domain panels and alert links remain usable. A run without profile evidence shows no selected-node measurements. |
| G02 | Select `/robot1` beside `/robot10`. Include nested, root-level and repeated names in separate scopes and agents. Try a dotted scope alongside a regex-confusable one. | Exact selections stay isolated. The domain totals, independent log selection and unrelated timer plots remain available. Missing scope data cannot silently switch to another run. |
| G03 | Keep the domain count stable through planner loss and recovery. Include duplicate and never-seen names. | Read Visible, Pending, Missing and Visible in order, the correct positive or zero count, and the previous sighting while absent. Waiting has no invented timestamp. A retired wildcard disappears from the table but remains in history. |
| G04 | Fail graph discovery and stop both processes. Inspect the last instant before the three-period deadline and the deadline itself. | Failed discovery shows Unknown. Silence shows Stale at the deadline. Both hide current counts, including missing, without erasing a known last sighting. No recent evidence never produces a healthy zero. |
| G05 | Click the planner with a namespace, topic, logger, severity and time selected. Zoom into its absence. | The link preserves those selections. The node history narrows. Compare matched and visible publishers, partial or unavailable coverage, a quiet plan, active scan, receipt rate, gaps and warning in the same window. |
| G06 | Try disabled logs, a fresh WARN floor with zero matching lines, stale policy, and exact logger and severity selections. | Policy, decisions and matching count remain distinct. Only forwarded records appear. The same metadata predicates apply to lines and count. A datasource error fails qualification. |
| G07 | Regenerate the dashboard and exercise installed packages and the qualification kit. | The authored and shipped JSON agree. The provisioned queries match the install. Preserve query evidence and visual checks for populated, partial, empty, unprofiled and stale views. |

Run the [dashboard checks](../qualification/README.md#profile-dashboard) and retain their results alongside [live collection](#live-acceptance) and [presence](#presence-acceptance) evidence. Replay verifies the backend with controlled input. The installed ROS trial and stock Nav2 pilot independently verify discovery and application behavior.

## M5 release rehearsal

Start with the [native rehearsal procedure](../qualification/README.md#native-release-rehearsal). The unit under test is one Linux operator ZIP and its matching Debian package. The native Rust agent and profile library come from that package. Python drives real ROS 2 Lyrical processes, captures OTLP, and reads the installed dashboard through Grafana. The [Rust scorer](../qualification/rehearsal/score.rs) validates both evidence directories offline. A host pass covers one CPU. A matrix pass requires two complete native runs.

### Rehearsal acceptance

| ID | Required evidence on AMD64 and ARM64 |
|---|---|
| Q01 | Match the named ZIP and Debian package to unique entries in the trusted checksum file. Verify the ZIP inventory, source files, version, architecture, revision and lockfile. Record the exact agent, library, dashboard, fixtures, image identities and installed package list. Reject a reused evidence directory. |
| Q02 | Install the Debian file in a fresh container. Require matching versions, identical runtime trees, installed notices, usable ABI, valid example profile and a successful strict launch check for both installations. Run preview and live collection through the installed command on Fast DDS, remove the package and check both commands and the runtime directory are gone. |
| Q03 | For the ZIP on each of Fast DDS, Cyclone DDS and Zenoh, run two-robot preview and both live log policies. Require zero preview application subscriptions and exporter connections. With reliable observation, witness 1 → 2 → 1 visible writers. Require 0 → 1 → 1 matched on DDS and 1 → 2 → 1 on Zenoh. Require one receipt, retirement and no sibling reader. |
| Q04 | Replay the dashboard cases and independently run a live incident for each middleware. Require four graph nodes throughout, planner Visible → Missing → Visible, plan publishers 1 → 0 → 1, one fresh scan receipt and a WARN during the absence, then an ERROR after recovery. Disable logging in the control. With logging enabled, forward exactly the two allowed records and reject at least three controls. Preserve the privacy checks in L01–L08. |
| Q05 | Check Grafana against the packaged dashboard. Require scoped Mimir and Loki responses for the witnessed incident and stale history after observer shutdown. Fresh-only views must clear. Verify metrics, log and trace delivery separately. Preserve all 45 replay queries and 27 live queries per middleware, including intentional empty results. |
| Q06 | Under Fast DDS with signed SROS2 Enforce permissions, test literal denial, wildcard denial and default deny. Require a direct public reader and a rejected private reader, both streams at the authorized witness (30 each), one verified observer denial, 31 public receipts including warm-up and zero private receipts. No denied name or payload canary may leak through the checked outputs. |
| Q07 | Compare explicit and profile selection on the same workload. Both must observe 80 of 80 measured messages, sample both processes 80 times and receive at least two metric batches. Require three wildcard reattachments, one receipt per cycle, three retirements and no duplicate or excluded readers. Record bandwidth and RSS for each pair. |
| Q08 | Run the stock unprofiled Nav2 pilot on Fast DDS. Require three verified plans, the injected late callback, the original deadline and span checks with at most 250,000 ns boundary error, the expected INFO message, matching timer panels and empty profile freshness. |
| Q09 | Reject failed, timed-out, incomplete or mixed runs. All phases must use the expected images and agent. Both CPUs must agree on revision, version, lockfile, dashboard and fixture digests. Keep distinct native agent hashes. Record a rehearsal result without granting release approval. |

The Q07 comparison uses reliable subscriptions and disables logs in both modes. After warm-up, the fixture targets 20 Hz for 80 publications and sends a 64 KiB payload to an excluded sibling alongside each publication. Divide the received OTLP protobuf body bytes by elapsed monotonic time through the last receipt. This excludes HTTP headers, DDS traffic and unrelated network activity. Take the largest paired agent and observer RSS sum from the 80 samples. Shared pages can count twice and short peaks can fall between samples. Report absolute values and profile-to-explicit ratios. This comparison sets no performance budget and leaves V5 thresholds unchanged.

A failed prerequisite, missing host or unavailable service leaves the matrix incomplete. Retain failed attempts separately and retry in a new directory. The [visual checks](#dashboard-acceptance), [full ROS acceptance](acceptance-tests.md) and [release policy](releasing.md#release-policy) remain separate requirements. Development packages marked `local-workspace` cannot qualify a commit or the published RC.
