# Roskva C++ companion

This optional companion instruments executor dispatch in a matching ROS 2 Lyrical component container. Dispatch can include setup, cleanup or a skipped user callable. Use a separate workload test before relying on timing.

## Run an extracted companion

Verify the archive and extract it into a private directory. Activate the stock ROS environment and select the middleware used to build the profile. Start the matching agent separately. Set `ROSKVA_TOKEN` and `ROSKVA_PORT` to the agent's local credentials and port. Keep exporter credentials with the agent.

Roskva requires `runtime.activation` to be `roskva-env-v1` in `profile.json`. Older recorders read different environment variables and can load without capturing dispatches. Rebuild the companion and rerun qualification to obtain a matching profile.

From the extracted directory, start one container in an isolated domain.

```bash
python3 launch_profile.py run --strict -- --executor-type single-threaded
```

Use `multi-threaded` for the other standard executor. Load components through your usual ROS tooling. Alternatively, run `roskva doctor --companion DIR` and pass `--companion DIR` to a managed launch. Avoid starting the same workload twice.

## Check capture and roll back

The launcher checks OS, architecture, middleware and hashes of the stock container, stock runtime and provider. A strict mismatch stops launch. Verify dispatch spans from the expected process. For native deadline checks, require `verified.timer_deadline` in `profile.json`. A dispatch-only profile cannot establish timer deadlines.

The recorder buffers up to 512 records in memory. Inspect `native_capture_loss` for known drops and `producer_connection_gap` for interruptions. The extent of a gap can be unknown. To roll back, stop the instrumented container and launch it normally with the original environment. Leave system libraries and loader security settings intact.

Maintainers can find build and witness procedures in `qualification/callbacks.md` in the source tree.
