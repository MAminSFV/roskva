# Roskva telemetry agent

The `roskva` crate installs one executable, `roskva-agent`.
It receives ROS 2 telemetry over local TCP or reads
newline-delimited events from stdin. It exports metrics, logs and traces using
OTLP over HTTP. It does not discover ROS nodes on its own.

## Install

Once the candidate is published, install it from crates.io.

```sh
cargo install --locked --version 0.1.0-rc.3 roskva
roskva-agent --help
```

From an unpacked crate, install with `cargo install --locked --path .`.
To replay the included synthetic events against a local collector, run this
from the crate directory.

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 roskva-agent replay < protocol/v1.ndjson
```

Remove the agent with `cargo uninstall roskva`. For the `roskva` operator CLI,
observer and launch adapters, use the [Python package](https://pypi.org/project/roskva/).
It already includes its matching agent.
