# Clock and robot-scope qualification kit

Extract the test kit and the agent package into separate directories. On the target, activate its installed ROS 2 Lyrical environment and a matching Python interpreter with `opentelemetry-proto`, `example_interfaces`, `std_msgs`, `rcl_interfaces` and `rosgraph_msgs`. Run the following commands from the extracted test kit. Set `PRODUCT` to the absolute path of the extracted agent package. The commands reserve six local ROS domains and each requires a new output directory.

```sh
python3 verification/clock/qualify.py --product-root "$PRODUCT" --agent "$PRODUCT/roskva-agent" --first-domain 71 --out clock-1
python3 verification/security/scopes.py --product-root "$PRODUCT" --agent "$PRODUCT/roskva-agent" --first-domain 75 --out scopes-1
```

Pass `--reference-archive PATH_TO_AGENT_ZIP` to the clock command to include package-member hashes. Repeat both commands using fresh output directories to test another cold attachment. Preserve every attempt and its process exit status.

The clock trial checks paused, backward, forward and unknown timestamps, then ten client operations at full and zero sampling. The two-domain trial checks duplicate ROS names, selected-topic receipts, one-shot warnings, service spans, payload exclusion and series cardinality. Both fixtures record receiver-side readiness and finite drain deadlines. Warm-up records are tracked separately. The numbered scored requests and warnings are emitted once.

Each run records which installed product files and independent fixture sources it used. The test kit's `manifest.json` lists the SHA-256 of every bundled fixture. Maintainers can assemble it from the project checkout with `python3 verification/package.py --signal-tests --output dist`.

For offline review, the checkout provides `verification/check_signal_trial.py`. Supply the tested archive and either or both trial directories. It decodes the retained OTLP bodies and applies the clock and scope contracts using the independent ROS witnesses. The clock trial must have recorded its reference archive. The decoder needs `opentelemetry-proto`; ROS and the backends can be offline.

```sh
python3 verification/check_signal_trial.py --archive "$CORE_ZIP" --clock clock-1 --robots scopes-1 --out audit.json
```

### Pinned RoboStack userspaces

The ARM64 Ubuntu 24.04 and Debian 13 campaigns use the existing locked Lyrical environment through `verification/lgtm/robostack_python.sh`. Set its project, image, platform and trial directory variables as in the live Grafana campaign. Stage the external clock and security fixtures under `$TRIAL_DIR/verification`, along with the verifier-only protobuf modules under `verification/decoder`. The helper verifies every regular file in the sealed ZIP against the extracted product before starting ROS. It records the userspace, host kernel, interpreter, RMW and archive digest alongside the results.

```sh
runner=verification/lgtm/robostack_python.sh
fixture="$TRIAL_DIR/verification/lgtm/userland_signals.py"
bash "$runner" "$fixture" "$TRIAL_DIR" clock 165 "$TRIAL_DIR/signals-01/clock"
bash "$runner" "$fixture" "$TRIAL_DIR" scopes 165 "$TRIAL_DIR/signals-01/scopes"
```

Run these commands sequentially when reusing the same domain block. Use each output's `case` subdirectory with the offline scorer. A single campaign establishes one cold attachment per fixture.
