# Contributing to Roskva

## First change from a clean checkout

Run these commands from the repository root. Use Bash, Git, just, Python 3.11 or later with `venv`, and Rust with the [pinned toolchain](rust-toolchain.toml). The portable tests use loopback sockets and a separate Python environment. Install `jq`, OpenSSL and `sha256sum` to include the release promotion simulations. Use the ROS installation's Python for live tests.

```sh
just test-deps
.venv-verify/bin/python -B -m unittest observer.test_observer
just verify
just smoke
```

The focused test exercises the observer without ROS. [The recipes](justfile) run the Rust and Python suites, formatting and Clippy, then exercise a relocated runtime ZIP in a temporary directory. The first build needs access to the Rust crates and [pinned Python wheels](qualification/test-requirements.txt).

## Continuous integration

The separate [APT health check](.github/workflows/apt-health.yml) verifies signed metadata daily. Only the maintainer can [renew the snapshot](deployment/apt/README.md#renew-and-publish).

| Tier | When it runs | Checks |
|---|---|---|
| 1 · [Fast checks](.github/workflows/ci.yml) | Branch pushes | One Ubuntu AMD64 job runs actionlint, Rust formatting and Clippy, Python and Bash syntax checks, a locked test build, unit tests and portable regressions. These include the release and promotion simulations. |
| 2 · [Integration and coverage](.github/workflows/ci.yml) | PRs targeting `main` | One Ubuntu AMD64 job runs the lints and suites with coverage, then builds a release ZIP and checks the CLI, recovery and authenticated TLS export from a fresh installation. |
| 3 · [Full ROS acceptance](.github/workflows/verify.yml) | Manual dispatch or publication gate | Portable and live ROS jobs on AMD64 and ARM64, Grafana, the AMD64 userland trial and the full [Docker matrix](.github/workflows/docker-dropin.yml). Both CPUs run Fast DDS, Cyclone DDS and Zenoh with the exact release agents from the same workflow run. |
| 4 · [Release](.github/workflows/release.yml) | Manual dispatch | Two architecture builds run `just verify` and `just release`. Publication also requires an existing version tag, successful full acceptance and the [version-specific review](docs/releasing.md#release-policy). Candidates require maintainer approval of the AI-assisted report. Stable releases require signed V5 evidence. |

Push and PR runs skip changes confined to root Markdown or Markdown under `docs/`. Newer runs on the same ref cancel superseded automatic checks. When an open PR into `main` already has the exact pushed head, the push job exits after a read-only lookup. A failed lookup leaves fast checks enabled. Only dependency downloads are cached. The manual tiers use separate jobs and fresh builds.

Use **Actions → Full ROS acceptance → Run workflow** for a candidate. Select the candidate ref. The individual Docker and AMD64 userland workflows also support manual diagnostics. Running a component alone does not qualify a release. Manual dispatch requires the corresponding workflow on the default branch. Avoid a skip directive on a PR head when you need hosted checks.

### Reproduce the automatic checks

Run `just lint` and `just test` for the fast tier. CI also runs actionlint on the workflow files. Use `just smoke` for the relocated runtime check. The smoke fixtures open loopback sockets and require OpenSSL and unzip.

Run `just coverage` with cargo-llvm-cov 0.9.4, the pinned Rust toolchain's `llvm-tools-preview` component and Clang/LLVM 18 on Ubuntu, or the Xcode command line tools on macOS. CI installs the [checksum-pinned tools](deployment/ci-tool.sh). The PR job summary shows line coverage by suite and file without using GitHub artifact storage. Run `just coverage` locally for the three LCOV files under `results/coverage/`.

- `rust.lcov` covers the Rust agent under Cargo unit and integration tests.
- `python.lcov` covers the Python adapters and CLI in the test interpreters. Separate application processes are outside this measurement.
- `recorder.lcov` covers the C++ recorder under the lifecycle, admission and queue tests.

Reports must contain measured lines. The percentages are informational. Instrumentation is confined to portable tests. Timing acceptance uses ordinary Release binaries and the [frozen timing limits](native/tests/dispatch-timing-limits.json).

## Where changes belong

Keep ROS behavior in [adapters](adapters/). The original import paths remain available. Keep `launch/` free of `__init__.py` so applications can import ROS launch. The operator ZIP, wheel and Debian package share one runtime file list. The qualification kit adds test harnesses and sources. The C++ companion ships separately.

| Responsibility | Start here | First check |
|---|---|---|
| Operator commands, diagnostics and process supervision | [Entry point](roskva), [commands](roskva_cli/main.py), [diagnostics](roskva_cli/diagnostics.py) and [child management](roskva_cli/supervision.py) | [CLI](launch/tests/test_cli.py) and [launch isolation](launch/tests/test_isolation.py) |
| Graph, selected topics, services and ROS logs | [Observer](adapters/observer/__main__.py), [record mapping](adapters/observer/core.py) and [reader policy](adapters/observer/secure_readers.py) | [Observer tests](observer/test_observer.py) |
| Python callback timing and profile checks | [Launcher](launch/roskva.py), [prefix](launch/launch_prefix.py) and [rclpy provider](adapters/rclpy/provider.py) | [Provider tests](launch/tests/test_provider.py) |
| Python producer queue, authentication and reconnect | [Sender](adapters/shared/roskva_wire.py) | [Managed recovery](launch/tests/managed_recovery.py) |
| C++ dispatch timing and activation | [Recorder](adapters/rclcpp/callback_recorder.cpp) and [profile selection](native/launch_profile.py) | [Native qualification](qualification/callbacks.md#c-dispatch) |
| Event decoding, correlation, aggregation and export | [Input](src/input.rs), [service pairs](src/correlation.rs), [event handling](src/telemetry.rs), [metric storage](src/telemetry/metrics.rs), [exporter](src/export.rs) and [agent loop](src/main.rs) | [OTLP integration tests](tests/export_pipeline.rs) |
| Runtime packages, dashboards and release checks | [Inventories](deployment/inventory.py), [runtime builder](deployment/runtime.py), [local stack](docs/dashboard.md) and [release driver](deployment/release.py) | [Archive tests](deployment/tests/test_release.py) |
| Qualification | [Kit packaging](verification/package.py), [timing harness](qualification/timing.md) and [support limits](docs/readiness.md) | [Acceptance scenarios](docs/acceptance-tests.md) |

## Choose the next check

```sh
cargo test --locked timer_spans_preserve_exact_deadline_outcome
cargo test --locked --test export_pipeline
.venv-verify/bin/python -B -m unittest discover -s protocol
.venv-verify/bin/python -B -m unittest discover -s launch/tests -p 'test_provider.py'
.venv-verify/bin/python -B launch/tests/managed_recovery.py --agent target/release/roskva-agent
```

Rebuild with `just build` after Rust edits before exercising the release binary. The recovery check starts a local receiver and kills its own agent. It checks for one workload start, a visible gap and a fresh span after restart. Run the agent from `target/release/` in a checkout or from the archive root in an extracted kit. See the [agent transport](protocol/README.md#transport) for authentication and status queries.

For changes to ROS discovery or capture, run the [Docker acceptance matrix](.github/workflows/docker-dropin.yml) on the relevant Linux architecture and middleware. For native timers follow the [companion procedure](qualification/callbacks.md#native-timer-deadlines). For a release use the [Linux timing campaign](qualification/timing.md#run-the-complete-linux-target-matrix) and the [release checks](docs/releasing.md) against the exact runtime archive. Record platform, profile, artifact digest, commands, results and any skipped cases. Keep historical measurements intact.

## Qualification and evidence

See [qualification](qualification/README.md) for targets and prerequisites. Run `just qualify` to list targets. Activate the environment with the required dependencies first, for example `source .venv-verify/bin/activate` followed by `just qualify timing --help`. Hardware runs require an explicit target and its own inputs. Use `results/` for captures and `dist/` for packages.

Edit the tools in `qualification/`. The compatibility paths in `verification/` point to the same sources. Keep raw measurements, logs and keys out of commits. Share a minimal synthetic reproduction with expected and actual behavior.

## Licensing

Use `SPDX-License-Identifier: Apache-2.0` and an accurate `SPDX-FileCopyrightText` header on new project source files. Keep executable shebangs first. Retain upstream attribution and mark changes to third-party files. When changing locked dependencies or the Rust toolchain, [regenerate and review the notices](docs/package-ownership.md#reproduce-the-bundle).
