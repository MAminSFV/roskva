# Local event protocol v1

The version belongs to this document and the [replay fixture](v1.ndjson). Adding a
`version` field to a frame breaks existing readers. Change the
[Rust decoder](../src/input.rs), [Python sender](../adapters/shared/roskva_wire.py)
and [native recorder](../adapters/rclcpp/callback_recorder.cpp) together when
evolving this contract. Keep older fixtures as compatibility tests.

## Transport

- `serve` accepts TCP on 127.0.0.1 at `ROSKVA_PORT` (default 43190).
  Send `ROSKVA_TOKEN` (16–256 non-space printable ASCII bytes) followed by
  LF. Wait for `OK\n` before sending events. A wrong token closes the session.
  The separate `STATUS <token>\n` request returns one JSON status line and closes.
  Keep credentials out of event streams and fixtures.
- `replay` reads the same events from stdin without a handshake. Send one
  UTF-8 JSON object per line, at most 32,768 **bytes** before a required LF.
  EOF between frames ends input. An oversized line or EOF inside a frame ends
  the live connection and counts as invalid input, or fails replay.
- A complete line with malformed JSON or an invalid event increments
  `invalid_input`. Live ingestion continues on the same connection. Replay
  stops at the first invalid line and exits unsuccessfully. A valid prefix
  may already have produced output.
- Live input can drop events under pressure. Authentication acknowledges the
  connection only. Replay waits for queue space and flushes at clean EOF.

## Fields

Every object requires a string `type` from the first column below. The decoder
rejects unknown fields, including inside `timer`. Types `u32`, `u64` and `i64`
are JSON integers in the corresponding unsigned or signed range. Other fields
are strings unless specified. A nullable field can be omitted or set to
`null`. Log source locations have separate defaults and reject `null`.

| type | Required in addition to type | Nullable |
| --- | --- | --- |
| graph | `nodes`, `publishers`, `subscriptions` (all u32) | — |
| topic | `topic`, `count` (u32), `coverage` | `gap_ns` and `receipt_unix_ns` (u64), `visible` and `matched` (u32) |
| profile_poll | `observed_unix_ns` and `interval_ns` (u64), `graph_available` and `logs_enabled` (boolean), `deferred_nodes` and `log_min_severity` (unsigned integers), `nodes` (array) | — |
| log | `body`, `logger`, `severity` (u32), `stamp_ns` (i64), `clock` | `observed_unix_ns` (u64) |
| service | `service`, `gid`, `sequence` (i64), `phase` (`request` or `response`), `stamp_ns` (i64), `clock`, `epoch` (u64) | — |
| callback | `boundary` (`invoke` or `dispatch`), `kind` (`subscription`, `timer` or `service`), `runtime`, `entity`, `process`, `invocation`, `duration_ns` (u64), `outcome` | `start_unix_ns` (u64), `delivery`, `entity_instance`, `timer` (object below) |
| health | `reason`, `count` (u64) | — |

For logs, optional `file` and `function` default to empty strings and `line`
(u32) defaults to zero. A signed source stamp survives as an attribute even
when the clock cannot place the log on the Unix timeline. The observer sends
receipt time separately. Service correlation requires positive Unix stamps,
matching service, client GID, sequence and clock epoch. Topic snapshots carry
a zero count and observations carry a message increment. Only a positive
increment may carry `receipt_unix_ns`, the observer's Unix receipt time.
Discovery updates cannot advance this time. Gaps use the steady clock.

The Python hook reports `rclpy` / `invoke` at callable execution. The native
recorder reports `rclcpp` / `dispatch` around executor dispatch. Treat process,
entity and invocation IDs as opaque strings. A missing timeline anchor still
allows a duration measurement.

A timer's schedule object requires `start_delay_ns` (u64), measured from
scheduled release to the start of that same invocation on a steady clock.
Its nullable `deadline_ns` (u64) is a budget from release. A valid budget
is positive and fits i64. Release-to-finish is `start_delay_ns + duration_ns`
and must also fit i64. A miss requires **strictly greater** than the budget.
A legacy timer without a schedule contributes duration and
`timer_schedule_unavailable`. A known delay with no budget contributes timing
without a deadline check. Bad timing values or timing on a non-timer produce
`invalid_timer_timing` after decoding.

## Profile polls and freshness

Before launching a profiled observer the supervisor requires integer
`profile_protocol: 1` in authenticated agent status. The original producer
handshake, callback frames and unprofiled graph totals remain unchanged.
Send one complete `profile_poll` per observation attempt. Each poll replaces
the preceding selection in this scope. An unavailable graph still produces a
poll, so the agent can distinguish a discovery failure from a silent observer.

```json
{"type":"profile_poll","observed_unix_ns":1700000000000000000,"interval_ns":3000000000,"graph_available":true,"deferred_nodes":0,"logs_enabled":true,"log_min_severity":30,"nodes":[{"name":"/lab/driver","state":"visible","instances":2,"last_seen_unix_ns":1700000000000000000},{"name":"/lab/planner","state":"missing","instances":0,"last_seen_unix_ns":1699999994000000000}]}
```

- Unix times in profile polls and topic receipts must be positive and fit
  i64 nanoseconds. The poll interval ranges from 100,000,000 to 20,000,000,000 ns.
- `deferred_nodes` counts matching names that could not be admitted, from
  0 to 4,096. It must be zero when the graph is unavailable. The frame
  includes only admitted names. Log metadata reports
  the effective reader setting and ROS severity floor (10, 20, 30, 40 or 50
  when enabled, 0 otherwise). Keep selection patterns and logger names out
  of polls.
- Each of up to 64 node rows requires a unique fully qualified ROS `name`
  of at most 256 bytes and a `state`. The nullable fields are `instances`
  (u32) and `last_seen_unix_ns` (u64). Reject invalid rows as a unit with
  their poll. Visible instances and deferred names together must fit the
  4,096-entry graph limit. Counts describe graph entries sharing the name, without
  establishing process identity or lifecycle state.

| Wire state | Graph available | Instances | Last seen |
|---|---|---|---|
| `waiting` | true | 0 | absent |
| `visible` | true | 1–4,096 | exactly the poll timestamp |
| `pending`, `missing` | true | 0 | required, no later than the poll |
| `unknown` | false | absent | optional, no later than the poll |

Status exposes `observation` as null until a poll arrives. It then reports
the latest poll fields with `age_ns` and `fresh`. The producer and agent share
a host. Age starts at the absolute difference between the poll and receipt
Unix times, then advances on the monotonic clock. At three intervals without
new evidence the agent reports `fresh: false`, clears graph availability and
marks the retained rows `stale` with null counts. Producers cannot send
`stale` as a wire state. Independent graph traffic cannot refresh these rows.
When both agent and observer stop, consumers must also compare the last poll
time with the current time. See the [observation contract](../docs/observation-profiles.md)
for the disappearance and recovery rules.

## Regression checks

Run from the checkout with the verification environment and debug binary.

```sh
just test-deps
cargo build --locked
.venv-verify/bin/python -B -m unittest discover -s protocol
```

The suite runs the Rust agent against a disposable loopback OTLP receiver.
It exercises observer conversions and the Python hook with stand-in ROS
objects. On Unix with a C++17 compiler it also builds and runs the native
recorder driver. These checks require no ROS graph or historical archive.

The [original valid stream](v1.ndjson) keeps the six legacy event types for
comparison with earlier binaries. With full sampling,
expect one log, a 30 ns service span, three callback spans and cumulative
metrics. Invocation `001` meets its budget exactly, `002` misses by 1 ns and
`003` has no schedule. Compare fixed timestamps and ID strings while allowing
generated trace and span IDs and metric collection timestamps to vary.

Each line of [v1-invalid.ndjson](v1-invalid.ndjson) independently violates the
schema. In order, the errors are an added version, a negative count, a null
source filename, an unknown phase, a numeric invocation ID, an unknown
schedule field and a missing count. Additional cases cover a receipt on a
snapshot, a zero receipt time, a short poll interval, an invalid severity
floor, duplicate names, missing during a graph failure, a producer claiming
staleness and an unknown node field. The [protocol tests](test_protocol.py)
generate the valid profile replay with a current Unix timestamp and verify
the maximum selection fits a single frame. The live test compares authenticated
status with decoded OTLP across missing, stale, unknown and recovered states.
The suite also constructs malformed JSON, boundary-length lines and truncated
streams as bytes.

## Compare two agent builds

Use the optional reference binary when changing aggregation or export. From the repository root, point `ROSKVA_REFERENCE_AGENT` at a trusted executable built before the change, then run `cargo test --locked --test export_pipeline`. The tests launch both executables locally with the same input, an isolated receiver and a fixed service instance. They check generated IDs and metric clock windows before removing those values for comparison. All other protobuf fields must agree, including timestamps from the producer, histogram buckets, attributes and ordering within a signal. Requests on independent signal workers can arrive in different orders.

Without a reference executable, the tests still check the contract at zero and full sampling, duplicate service events, timer overflow, export failures and the shared shutdown deadline.

## Agent interfaces and bounds

- `serve` accepts up to 32 connections. Restrict the local interface to trusted producers. See [transport](#transport) for authentication and frame limits.
- `ROSKVA_SAMPLE_RATE` accepts a fraction from 0 to 1. All eligible completed measurements reach cumulative histograms before trace sampling. A saturated capture path can lose records before aggregation. Service correlation retains at most 4,096 keys for 30 seconds within a collection session.
- Agent admission holds up to 512 input records, 512 regular metric series including eight reserved loss counters, and eight queued packets per signal. Logs, metrics and traces each have a worker and retry independently. Serving mode allows five seconds in total for export drain. Batches flush every second or at 128 pending spans or logs. Regular gauges expire after 30 seconds without fresh evidence. A process restart resets cumulative state. Histograms and monotonic counters carry their accumulation start time.
- One separate profile snapshot provides at most 199 gauge points (seven observer values plus three per name). A new poll replaces those rows atomically. The agent retains the last snapshot during a stall and timestamps the stale transition at its deadline. Repeated exports preserve both the last poll time and that deadline.
- Use `OTEL_EXPORTER_OTLP_ENDPOINT` or per-signal `OTEL_EXPORTER_OTLP_{LOGS,METRICS,TRACES}_ENDPOINT`, global `OTEL_EXPORTER_OTLP_HEADERS` and `OTEL_EXPORTER_OTLP_CERTIFICATE`. Credentials remain in the exporting agent. Base URLs retain their query string after the signal path is appended. Signal-specific URLs are used as supplied. The agent requires HTTP 200 with an `application/x-protobuf` response. It retries transport errors and HTTP 408, 429, 502, 503 and 504 up to three total attempts with bounded backoff. Local stderr and `ros2.collection.events` report data loss and rejected exports. Transport has no per-event durable acknowledgement.
- Resource configuration uses `ROSKVA_SCOPE`, `ROSKVA_INSTANCE` and optionally `ROSKVA_ROBOT`. A missing instance ID gets a random value per run. Set a distinct, stable ID per agent for longitudinal queries. The reference deployment promotes bounded resource labels for dashboard filtering.
