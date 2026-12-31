# Qualification

Start with [support and limits](../docs/readiness.md). The [acceptance scenarios](../docs/acceptance-tests.md) define pass criteria. The [release policy](../docs/releasing.md#release-policy) defines which evidence a release needs. Numbered candidates defer physical timing qualification. Stable releases require independent review of both [V5 campaigns](timing.md).

[Full ROS acceptance](../.github/workflows/verify.yml) uses the agent from each native release ZIP. Run the installed Lyrical and Docker trials on the [pinned ROS core image](../deployment/release-images.json). Unknown rclcpp versions fail before building the companion.

The Ubuntu shutdown audit checks both normal and instrumented launches. At the wait-set constructor, the unhandled reference must reproduce the invalid-context error and the example must exit cleanly. At the loop boundary both must exit cleanly.

## Choose a check

Run from the repository root. `just verify` and `just smoke` exercise the portable paths without ROS. `just qualify` lists the targets below. Use `just qualify TARGET --help` in the target environment for exact options. Listing runs no campaign.

| Target | What it checks |
|---|---|
| `live` | [Live node presence, recovery, topic admission and filtered logs](../docs/observation-profiles.md#live-acceptance) |
| `load`, `rehearsal` | [Matched load and native release rehearsal](#native-release-rehearsal) |
| `profiles` | [Two-robot discovery and profile selection](../docs/observation-profiles.md#acceptance-gates) |
| `clock`, `service`, `scopes` | [Clock provenance, correlation and isolation](#signals-and-security) |
| `security`, `middleware`, `zenoh` | Reader permissions, installed Cyclone DDS witnesses and Zenoh controls |
| `dashboard`, `promql` | [Profile dashboard replay and offline query checks](#profile-dashboard) |
| `lgtm`, `export` | [Grafana queries and OTLP delivery](#backend-and-recovery) |
| `lifecycle`, `recovery`, `outage` | Workload continuity, agent restart and gateway recovery |
| `timing` | [V5 workload and resource budgets](timing.md) |
| `platform`, `macos`, `userland` | [Loader and userland experiments](#other-platforms) |

For execution boundaries, follow [Python and C++ callback checks](callbacks.md). Edit harnesses here. The paths in `verification/` support older commands. `just qualification-kit` packages both paths for ZIP extractors. Use the exact operator ZIP for release timing.

## Prepare a trial

Use an isolated domain with no actuators. Source ROS 2 Lyrical and any overlays, then activate a matching Python environment with the [decoder dependencies](test-requirements.txt). Install the fixture interfaces before live tests. Use fresh output paths and unused domains. Record the revision, package hashes, target, middleware and frozen limits. Retain failures and raw evidence privately.

### Live observation profiles

Install the matching operator package and use an empty local domain. Run `just qualify live --domain 91 --roskva /usr/bin/roskva`. The trial checks authenticated agent status and loopback OTLP. Both trials check the effective log policy, observer freshness, graph availability and the last topic receipt time.

With logging enabled the fixture replaces a selected planner with an unrelated node, then restores the planner. At each stable phase the independent ROS witness and exported graph must report four nodes. Require visible, missing and visible again for the planner, a frozen last-seen time during absence and a newer time after recovery. While the planner is missing, verify one scan receipt in the same snapshot and receive the expected warning before restoring it. The wildcard driver must remain visible and an unseen literal must keep waiting. Check that sibling and excluded names stay private. Periodic exports may miss transient states. The portable tests cover individual reconciliation steps.

### Native release rehearsal

Use one native AMD64 and one native ARM64 Linux machine with Docker Compose v2, Rust from the repository toolchain, Python 3.11+ and Just. Start from the same clean commit on both. Keep the source checkout and the trusted checksum file from the build. Each host needs its own matching ZIP and Debian package.

```bash
just verify
just smoke
just release
just rehearsal-image
cpu=$(python3 -B -c 'from deployment.runtime import architecture; print(architecture())')
just rehearse "dist/release/$cpu" "results/rehearsal-$cpu" "$(git rev-parse HEAD)"
```

The driver checks the package inputs before starting Docker. Each phase uses a disposable container with a read-only runtime and fixtures. Installation and SROS2 run without external networking. The remaining phases use a dedicated internal Compose network with no host ports. The driver removes its stack and volumes on exit. Keep the entire new evidence directory, including `run.json`, phase logs, package lists and query results. A failed phase returns nonzero even if later phases succeed. Inspect its `trial.log` and retry in a fresh directory.

Copy both evidence trees to a review machine. From the same checkout, rescore the raw JSON for [Q01–Q09](../docs/observation-profiles.md#rehearsal-acceptance). The command prints the CPU identities, OTLP body rates, peak RSS values and pairwise ratios.

```bash
just score-rehearsal "$(git rev-parse HEAD)" results/rehearsal-amd64 results/rehearsal-arm64
```

For development, use `local-workspace` in place of the revision only for packages whose manifest carries that marker. To use separate local Lyrical and Nav2 images or a pinned dashboard mirror, see `just qualify rehearsal --help`. This lower-level command collects evidence only. To isolate a workload discrepancy, run `just qualify load --roskva /usr/bin/roskva --domain 91 --out results/load.json` in a disposable Lyrical domain with the decoder active. Start a local router for Zenoh. Keep workload data private.

## Signals and security

After `just build`, run the following on Linux with `example_interfaces`, `std_msgs`, `rosgraph_msgs` and `rcl_interfaces`. Reserve domains 142–145 and 153–154. For the last check, use domain 131, security-enabled Fast DDS, OpenSSL and the ROS security CLI.

```bash
mkdir -p results
agent=target/release/roskva-agent
just qualify clock --agent "$agent" --first-domain 142 --out results/clock
just qualify scopes --agent "$agent" --first-domain 153 --out results/scopes
just qualify security --agent "$agent" --domain 131 --out results/access.json
```

- **Clock** — Exercise paused, backward, forward and unknown clocks. Compare verified Unix service pairs at full and zero sampling. Sampling must preserve histogram counts. Use the [standalone kit](signal-tests.md) to check an extracted product.
- **Scopes** — Verify two robots with identical local names remain distinct through endpoint churn. The fixture caps each at 28 logical metric series.
- **Access** — Check the signed grant and independent witness. Require positive public receipts, zero private receipts and no denied name in OTLP. Search diagnostics and telemetry for both payload canaries. Review [reader denial limits](security/reader_prefilter.md).
- **Cold starts** — The [Cyclone DDS trial](docker/operator.sh) runs 20 starts per CPU. The client provider must capture all three permitted calls per start with exact timestamps. Score the passive observer separately. A graph match can precede actual delivery.

## Profile dashboard

Run from the checkout or extracted qualification kit. The [G01–G07 scenarios](../docs/observation-profiles.md#dashboard-acceptance) combine automated and visual checks. The checks use the dashboard's own expressions. Keep generated evidence private.

1. Run `just verify` for the portable JSON, query wiring, replay scorer, workflow and packaging checks. With Prometheus 3.5.0 `promtool` on PATH, run `just qualify promql --out results/dashboard-rules.json`. This evaluates scope collisions, observer identity, poll boundaries, gaps, retirement, recovery, topic gauges and empty ranges offline.
2. On a disposable local stack, run the commands below. The test sends synthetic polls, topic observations and logs through two Rust replay agents under unique scopes. It checks the provisioned instant and range queries through Grafana's Mimir and Loki proxies. Both success and failure produce evidence with the agent hash, scopes, transition times, queries and returned samples.

```bash
cargo build --locked
docker compose -f deployment/compose.yaml up -d
python3 deployment/check.py
just qualify dashboard --agent target/debug/roskva-agent --out results/profile-dashboard.json
```

3. Follow the [operator walkthrough](../docs/dashboard.md#investigate-a-missing-planner) using a test graph and the same installed dashboard. Record Grafana version, source revision, exact scope and range, browser size and screenshots for G01–G07. Verify a planner click and a time drag, empty selection after auto-refresh, disabled and unmatched logs, partial coverage, loss of discovery, stale observer and recovery. Repeat the [unmodified Nav2 pilot](../docs/dashboard.md#nav2-demo) and verify its INFO message, timer panels and span history. Stop the test stack with `docker compose -f deployment/compose.yaml stop`.

The full verification workflow runs the offline PromQL and provisioned replay checks in its LGTM job. Preserve the separate live ROS, visual and Nav2 evidence before claiming release qualification.

## Backend and recovery

On a disposable Linux host, use Docker Compose v2, free ports 3000 and 4318 and an extracted qualification kit with `deployment/`. Set `PRODUCT_ROOT` and a fresh `EVIDENCE` directory to absolute paths. Set `CPP_WIRE` and `PYTHON_WIRE` to fresh OTLP captures from the handler and Python exception trials. Reserve domains 161 and 162.

```bash
set -e
stack=qualification/lgtm/stack.sh
bash "$stack" up "$PRODUCT_ROOT" "$EVIDENCE"
sha256sum verification/security/robots.py > "$EVIDENCE/inputs.sha256"
just qualify lgtm replay --cpp "$CPP_WIRE" --python "$PYTHON_WIRE" --receipt "$EVIDENCE/replay.json"
just qualify lgtm live --product-root "$PRODUCT_ROOT" --harness-root "$PWD" --first-domain 161 --out "$EVIDENCE/domains"
just qualify lgtm query --cpp "$CPP_WIRE" --python "$PYTHON_WIRE" --live-dir "$EVIDENCE/domains" --out "$EVIDENCE/queries"
bash "$stack" snapshot "$PRODUCT_ROOT" "$EVIDENCE"
bash "$stack" down "$PRODUCT_ROOT" "$EVIDENCE"
```

Stop on errors and snapshot before teardown. Replay resends data. Queries read Grafana without resending. Check [Loki fields](lgtm/log_gate.py), [alerts](lgtm/alert_smoke.py) and [live delivery](lgtm/run_direct.sh) separately.

Run the outage workload against a fresh extraction of the exact archive.

```bash
just qualify outage --product-root "$EXTRACTED_CORE" --reference-archive "$CORE_ZIP" --domain 118 --out results/outage
python3 qualification/outage/audit.py results/outage --out results/outage/audit.json
```

Check matched but idle writers, partial coverage during HTTP 503, loss counters, fresh telemetry after recovery and unchanged workload identity. Use [pressure](outage/pressure.py) for queue saturation and [partial acknowledgements](outage/partial.py) for rejection accounting. Compare `--teardown-probe` with a fresh `--teardown-probe --stock-wheel` trial to diagnose shutdown.

## Other platforms

These are experiments outside the current release scope.

| Environment | Check |
|---|---|
| Linux userlands | Use [pinned AMD64 inputs](userland/lyrical-amd64/pixi.lock) and the [workflow](../.github/workflows/amd64-userlands.yml). Record the loaded libc, RMW, Python extension and package hashes. Separate emulated ABI checks from native ROS trials. |
| Ubuntu 24.04 and Debian RoboStack | Build the [client provider](userland/noble-arm64/package.sh) against each exact runtime. Check RCL and RMW digests separately from Python. Run [secured Cyclone](middleware/robostack-security/run.py) with literal, wildcard and default-deny grants in separate domains. Keep security enforcement enabled. |
| macOS and Windows | Test [loader selection](macos/dyld_control.py), application signing policy, mapped libraries and rollback on the actual [target](platform_smoke.py). Ad hoc loader tests cannot qualify a signed application. |
| Yocto | Add [the layer](../deployment/yocto/meta-roskva) with `bitbake-layers add-layer`. Set `ROSKVA_RELEASE_DIR` and a per-machine `ROSKVA_RELEASE_SHA256` for the qualification ZIP. Run `bitbake -c stage_release roskva`, then check the target loader, libc, licenses and installed image. Enable the observer only with a compatible ROS layer. |

## Reference models

Run `elan run leanprover/lean4:v4.34.0 lean qualification/ServiceCorrelation.lean` and repeat for the other models. [Service pairing](ServiceCorrelation.lean), [launch admission](LaunchOnce.lean) and [recorder admission](RecorderAdmission.lean) check model invariants. Use live trials for actual runtime behavior.

## Container memory

High hard file descriptor limits can increase LTTng UST memory at ROS import. The [test helper](../deployment/ros_container_limits.sh) caps soft and hard limits at 1,048,576 while preserving lower values. Compare peak RSS in fresh processes with and without the helper. Installed tools leave process limits unchanged.
