# Roskva telemetry agent

The `roskva` crate installs one executable, `roskva-agent`.
It receives ROS 2 telemetry over local TCP or reads
newline-delimited events from stdin. It exports metrics, logs and traces using
OTLP over HTTP. It does not discover ROS nodes on its own.

## Install

Once the candidate is published, install it from crates.io.

```sh
cargo install --locked --version 0.1.0-rc.4 roskva
roskva-agent --help
```

From an unpacked crate, install with `cargo install --locked --path .`.
To replay the included synthetic events against a local collector, run this
from the crate directory.

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 roskva-agent replay < protocol/v1.ndjson
```

Remove the agent with `cargo uninstall roskva`.

Use the Roskva operator package for the Python CLI, observer and launch
adapters. It includes the matching agent and the native profile library used
to reconcile live readers and filter ROS logs. Installing the standalone
binary alone provides the offline engine only for profile operations.

For offline profile checks, run `roskva-agent profile validate < navigation.yaml`.
This reads one v1 YAML document from stdin and returns JSON. The companion
`profile preview` mode accepts a JSON object containing a YAML string and a
discovery snapshot. Both exit before opening any telemetry connection.
