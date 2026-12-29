# Callback qualification

Compare a stock launch, the instrumented launch and rollback on the same workload. Record loaded libraries, executor, delivery mode and process identity. Require the same application behavior, no duplicate start and no callback telemetry on the stock path. See [launch options](../docs/ros.md#managed-launch) and [acceptance scenarios](../docs/acceptance-tests.md).

## Python invocation

Source Lyrical, activate a matching interpreter with `opentelemetry-proto` and use fresh domains. Set `EXTRACTED_CORE` to a clean extraction of `CORE_ZIP`. Run from the source root.

```bash
mkdir -p results
python3 launch/tests/startup_smoke.py --product-root "$EXTRACTED_CORE" --out results/startup
python3 launch/tests/async_smoke.py --product-root "$EXTRACTED_CORE" --reference-archive "$CORE_ZIP" --domain 98 --out results/async
python3 launch/tests/overlap_smoke.py --out results/overlap.json
```

- Check strict refusal, permissive fallback, telemetry loss and workload exceptions. Compare the error span with an independent witness.
- On both standard executors, check ordinary completion, future cancellation and suspended task cancellation. A cancelled future can return `None` normally. A cancelled handler must unwind through `finally`. Check invocation identity, ordering and both interval boundaries within 250 µs.
- Compare overlapping timers on two threads. A matching [profile](../launch/profiles) identifies the runtime. Verify actual spans as well.

For a local recovery check, run `just build` and `just test-deps`, then `.venv-verify/bin/python launch/tests/managed_recovery.py --agent target/release/roskva-agent`.

## C++ dispatch

On Linux, use [native/ci-linux.sh](../native/ci-linux.sh) with the release agent, colcon, the stock Lyrical components, `std_msgs`, `std_srvs`, rclcpp build dependencies and an isolated domain. For a manual build, use two fresh workspaces.

1. Build [the wheel](../native/wheel_components) against stock ROS first. Keep that binary unchanged.
2. In the overlay workspace, clone the stock rclcpp tag, 32.0.3 or 32.0.4, into `upstream`. Run `python3 "$CHECKOUT/adapters/rclcpp/prepare.py" --version 32.0.4 upstream src/rclcpp` with the matching version. Build with `colcon build --base-paths src --packages-select rclcpp --cmake-args -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release`. Match the stock ABI and toolchain.
3. Run [qualify.py](../native/tests/qualify.py) for both standard executors with `intra` and `rmw` delivery. Keep four distinct reports. Compare six dispatches with the independent witness. The sixth dispatch must have zero user calls. Check both endpoints and duration against the [frozen limits](../native/tests/dispatch-timing-limits.json). Clock brackets above 25 µs are inconclusive. The full error interval must fit within 250 µs.

## Native timer deadlines

Subscription reports alone qualify dispatch. For deadline support, let the packager build a temporary dispatch-only companion and run its schedule checks. Source the stock fixture, reserve domains 81–84 and set the agent, stock runtime and provider paths. Use a fresh `handler-timing` directory name. With the four passing reports in the current directory, run in Bash.

```bash
python3 native/package_profile.py --provider "$PROVIDER" --agent "$AGENT" \
  --stock-runtime "$STOCK_RUNTIME" --schedule-evidence handler-timing \
  --output companion.zip {single,multi}-threaded-{intra,rmw}.json
```

The [reset witness](../native/wheel_components/src/reset_witness.hpp) brackets a single steady clock read within 25 µs. Holding the group for 52 ms must make the first 40 ms release late under the 10 ms deadline. Require a later on-time completion. The [scorer](../native/tests/handler_timing.py) checks all six timer intervals within 250 µs, exact deadline outcomes, service intervals and whole-process histograms. The [V5 campaign](timing.md) separately measures workload performance.

## Nested dispatch and rollback

Build the [nested component](../native/tests/nested_component) in a fresh stock workspace with `colcon build --base-paths "$CHECKOUT/native/tests/nested_component" --packages-select roskva_nested_component`. Source `install/local_setup.bash` and return to the checkout. Use a matching extracted companion and ZIP.

```bash
python3 native/tests/qualify_nested.py --agent "$EXTRACTED_CORE/roskva-agent" --core-archive "$CORE_ZIP" --bundle "$EXTRACTED_COMPANION" --companion-archive "$COMPANION_ZIP" --out results/nested
```

The outer service drives an inner timer on the same OS thread. Check normal return, a caught typed exception and normal return again. Run both outer executors. Compare replies, mapped libraries, loss counters and histograms. Restore the [stock launch](../native/README.md#check-capture-and-roll-back) after testing.
