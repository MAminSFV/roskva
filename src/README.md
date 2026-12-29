# roskva-agent

The standalone Rust agent receives ROS 2 telemetry over local TCP or reads
newline-delimited events from stdin. It exports metrics, logs and traces using
OTLP over HTTP. It does not discover ROS nodes on its own.

From the unpacked crate, run `cargo install --locked --path .` and
`roskva-agent --help`. To replay the included synthetic events against a
local collector, run the following command.

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 roskva-agent replay < protocol/v1.ndjson
```

Use the Roskva operator package for the Python CLI, observer and launch
adapters. It already includes its matching agent.
