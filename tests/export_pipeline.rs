// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use opentelemetry_proto::tonic::{
    collector::{logs::v1::*, metrics::v1::*, trace::v1::*},
    common::v1::{KeyValue, any_value::Value},
    metrics::v1::{Metric, Sum, metric, number_data_point},
};
use prost::Message;
use std::{
    collections::{BTreeMap, HashSet},
    ffi::OsStr,
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

const RECORDS: &str = r#"{"type":"graph","nodes":2,"publishers":1,"subscriptions":1}
{"type":"log","body":"wheel smoke","logger":"wheel","severity":30,"stamp_ns":-5,"clock":"unknown"}
{"type":"log","body":"delayed","logger":"wheel","severity":30,"stamp_ns":-5,"observed_unix_ns":1700000000000000123,"clock":"unknown"}
{"type":"callback","runtime":"rclcpp","boundary":"dispatch","kind":"subscription","delivery":"intra","entity":"/ticks","process":"wheel-1","invocation":"1","duration_ns":5000000,"start_unix_ns":1700000000000000000,"outcome":"unknown"}
{"type":"service","service":"/add","gid":"ab","sequence":9,"phase":"response","stamp_ns":1700000000000000030,"clock":"unix","epoch":1}
{"type":"service","service":"/add","gid":"ab","sequence":9,"phase":"request","stamp_ns":1700000000000000010,"clock":"unix","epoch":1}
{"type":"service","service":"/add","gid":"ab","sequence":9,"phase":"response","stamp_ns":1700000000000000031,"clock":"unix","epoch":1}
"#;

const V1: &str = include_str!("../protocol/v1.ndjson");
const BUILT: &str = env!("CARGO_BIN_EXE_roskva-agent");

const PROTOBUF: &str = "application/x-protobuf";

fn receive(server: &TcpListener) -> (TcpStream, String, Vec<u8>) {
    let until = Instant::now() + Duration::from_secs(4);
    server.set_nonblocking(true).unwrap();
    let peer = loop {
        match server.accept() {
            Ok((peer, _)) => break peer,
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock && Instant::now() < until => {
                thread::sleep(Duration::from_millis(2))
            }
            Err(e) => panic!("waiting for exporter: {e}"),
        }
    };
    peer.set_nonblocking(false).unwrap();
    peer.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
    let mut reader = BufReader::new(&peer);
    let mut request = String::new();
    reader.read_line(&mut request).unwrap();
    let mut length = None;
    let mut protobuf = false;
    loop {
        let mut line = String::new();
        reader.read_line(&mut line).unwrap();
        if line == "\r\n" {
            break;
        }
        let (name, value) = line.trim_end().split_once(':').unwrap();
        if name.eq_ignore_ascii_case("content-length") {
            length = Some(value.trim().parse().unwrap());
        }
        if name.eq_ignore_ascii_case("content-type") && value.trim() == "application/x-protobuf" {
            protobuf = true;
        }
    }
    assert!(protobuf);
    let mut body = vec![0; length.unwrap()];
    reader.read_exact(&mut body).unwrap();
    (
        peer,
        request.split_whitespace().nth(1).unwrap().to_string(),
        body,
    )
}

fn respond(mut peer: TcpStream, code: u16, mime: &str) {
    let content_type = if mime.is_empty() {
        String::new()
    } else {
        format!("Content-Type: {mime}\r\n")
    };
    write!(
        peer,
        "HTTP/1.1 {code} Test\r\n{content_type}Content-Length: 0\r\nConnection: close\r\n\r\n"
    )
    .unwrap();
}

fn replay(endpoint: String, rate: &str) -> Command {
    agent(OsStr::new(BUILT), "replay", endpoint, rate)
}

fn agent(binary: &OsStr, mode: &str, endpoint: String, rate: &str) -> Command {
    let mut command = Command::new(binary);
    for (key, _) in std::env::vars_os() {
        if key.to_string_lossy().starts_with("OTEL_")
            || key.to_string_lossy().starts_with("ROSKVA_")
        {
            command.env_remove(key);
        }
    }
    command
        .arg(mode)
        .env("ROSKVA_INSTANCE", "oracle-fixture")
        .env("ROSKVA_SAMPLE_RATE", rate)
        .env("ROSKVA_SCOPE", "wheel-lab")
        .env("NO_PROXY", "127.0.0.1")
        .env("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
        .stdin(Stdio::piped());
    command
}

fn capture(
    binary: &OsStr,
    rate: &str,
    input: &str,
    expected_signals: usize,
) -> Vec<(String, Vec<u8>)> {
    let server = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = server.local_addr().unwrap();
    let listener = thread::spawn(move || {
        (0..expected_signals)
            .map(|_| {
                let (peer, path, body) = receive(&server);
                respond(peer, 200, PROTOBUF);
                (path, body)
            })
            .collect::<Vec<_>>()
    });
    let mut proc = agent(binary, "replay", format!("http://{address}"), rate)
        .spawn()
        .unwrap();
    proc.stdin
        .take()
        .unwrap()
        .write_all(input.as_bytes())
        .unwrap();
    assert!(proc.wait().unwrap().success());
    listener.join().unwrap()
}

fn exercise(rate: &str, expected_signals: usize) {
    let mut signals = Vec::new();
    for (path, body) in capture(OsStr::new(BUILT), rate, RECORDS, expected_signals) {
        match path.as_str() {
            "/v1/logs" => {
                let batch = ExportLogsServiceRequest::decode(body.as_slice()).unwrap();
                let record = &batch.resource_logs[0].scope_logs[0].log_records[0];
                assert_eq!(record.time_unix_nano, 0);
                assert!(record.observed_time_unix_nano > 0);
                assert_eq!(record.severity_text, "WARN");
                let delayed = &batch.resource_logs[0].scope_logs[0].log_records[1];
                assert_eq!(delayed.time_unix_nano, 0);
                assert_eq!(delayed.observed_time_unix_nano, 1_700_000_000_000_000_123);
            }
            "/v1/traces" => {
                let batch = ExportTraceServiceRequest::decode(body.as_slice()).unwrap();
                let spans = &batch.resource_spans[0].scope_spans[0].spans;
                assert_eq!(spans.len(), 2);
                assert_eq!(spans[0].name, "ros2.executor.dispatch");
                assert_eq!(
                    spans[1].end_time_unix_nano - spans[1].start_time_unix_nano,
                    20
                );
                assert!(spans[0].attributes.iter().any(|a| a.key == "ros2.delivery"));
            }
            "/v1/metrics" => {
                let batch = ExportMetricsServiceRequest::decode(body.as_slice()).unwrap();
                let resource = &batch.resource_metrics[0];
                let attrs = &resource.resource.as_ref().unwrap().attributes;
                for (key, value) in [
                    ("service.name", "roskva-agent"),
                    ("service.instance.id", "oracle-fixture"),
                    ("ros2.scope", "wheel-lab"),
                ] {
                    assert_eq!(attribute(attrs, key), &Value::StringValue(value.into()));
                }
                let scope = &resource.scope_metrics[0];
                assert_eq!(scope.scope.as_ref().unwrap().name, "roskva");
                let metrics = &scope.metrics;
                for name in ["ros2.callback.duration", "ros2.service.round_trip.duration"] {
                    let m = metrics.iter().find(|m| m.name == name).unwrap();
                    let Some(metric::Data::Histogram(h)) = &m.data else {
                        panic!("expected histogram")
                    };
                    assert_eq!(h.data_points[0].count, 1);
                }
            }
            _ => panic!("unexpected signal path {path}"),
        }
        signals.push(path);
    }
    signals.sort();
    signals.dedup();
    assert_eq!(signals.len(), expected_signals);
}
#[test]
fn full_sampling_sends_three_decodable_otlp_signals() {
    exercise("1", 3);
}
#[test]
fn zero_sampling_preserves_duration_metrics() {
    exercise("0", 2);
}

#[test]
fn blocked_logs_do_not_serialize_traces_or_metrics() {
    let server = TcpListener::bind("127.0.0.1:0").unwrap();
    let mut proc = replay(format!("http://{}", server.local_addr().unwrap()), "1")
        .spawn()
        .unwrap();
    let mut input = proc.stdin.take().unwrap();
    let log = RECORDS.lines().find(|s| s.contains("wheel smoke")).unwrap();
    input
        .write_all(format!("{log}\n").repeat(128).as_bytes())
        .unwrap();
    let (held, path, _) = receive(&server);
    assert_eq!(path, "/v1/logs");
    writeln!(
        input,
        "{}",
        RECORDS.lines().find(|s| s.contains("callback")).unwrap()
    )
    .unwrap();
    // Keep stdin open through the periodic flush. Closing it while a tick
    // is due can race a second metrics request against the mock's shutdown.
    let mut other = Vec::new();
    for _ in 0..2 {
        let (peer, path, _) = receive(&server);
        respond(peer, 200, PROTOBUF);
        other.push(path);
    }
    respond(held, 200, PROTOBUF);
    other.sort();
    assert_eq!(other, ["/v1/metrics", "/v1/traces"]);

    // EOF emits its own snapshot, even after the periodic one succeeded.
    drop(input);
    let (peer, path, _) = receive(&server);
    assert_eq!(path, "/v1/metrics");
    respond(peer, 200, PROTOBUF);
    assert!(proc.wait().unwrap().success());
}

#[test]
fn unexpected_success_status_or_media_type_is_unconfirmed() {
    for (code, mime) in [
        (204, PROTOBUF),
        (202, PROTOBUF),
        (200, "text/html"),
        (200, ""),
    ] {
        let server = TcpListener::bind("127.0.0.1:0").unwrap();
        let mut proc = replay(format!("http://{}", server.local_addr().unwrap()), "1")
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        drop(proc.stdin.take());
        let (peer, _, _) = receive(&server);
        respond(peer, code, mime);
        let result = proc.wait_with_output().unwrap();
        assert!(!result.status.success());
        assert!(String::from_utf8_lossy(&result.stderr).contains("invalid_reply"));
    }
}

#[test]
fn request_timeout_retries_preserve_paths_and_queries() {
    let server = TcpListener::bind("127.0.0.1:0").unwrap();
    let base = format!(
        "http://{}/org%2Fone/?team=demo",
        server.local_addr().unwrap()
    );
    for specific in [false, true] {
        let mut command = replay(base.clone(), "1");
        if specific {
            command.env("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", &base);
        }
        let mut proc = command.spawn().unwrap();
        drop(proc.stdin.take());
        for code in [408, 200] {
            let (peer, path, _) = receive(&server);
            respond(peer, code, "Application/X-Protobuf; version=1");
            assert_eq!(
                path,
                if specific {
                    "/org%2Fone/?team=demo"
                } else {
                    "/org%2Fone/v1/metrics?team=demo"
                }
            );
        }
        assert!(proc.wait().unwrap().success());
    }
}

// Preserve every decoded field, including order within a signal. Only the
// independent HTTP workers' request arrival order has no defined meaning.
#[derive(Debug, PartialEq)]
struct Signals {
    logs: ExportLogsServiceRequest,
    metrics: ExportMetricsServiceRequest,
    traces: Option<ExportTraceServiceRequest>,
}

fn attribute<'a>(attrs: &'a [KeyValue], key: &str) -> &'a Value {
    attrs
        .iter()
        .find(|a| a.key == key)
        .unwrap()
        .value
        .as_ref()
        .unwrap()
        .value
        .as_ref()
        .unwrap()
}

fn counters(metrics: &mut [Metric]) -> &mut Sum {
    let m = metrics
        .iter_mut()
        .find(|m| m.name == "ros2.collection.events")
        .unwrap();
    let Some(metric::Data::Sum(sum)) = &mut m.data else {
        panic!("expected collection counters")
    };
    sum
}

fn reason(sum: &Sum, name: &str) -> (usize, i64) {
    let (index, point) = sum
        .data_points
        .iter()
        .enumerate()
        .find(|(_, p)| attribute(&p.attributes, "reason") == &Value::StringValue(name.into()))
        .unwrap();
    let Some(number_data_point::Value::AsInt(n)) = point.value else {
        panic!("expected integer")
    };
    (index, n)
}

fn normalized(binary: &OsStr, rate: &str, input: &str) -> Signals {
    let mut bodies = BTreeMap::new();
    for (path, bytes) in capture(binary, rate, input, if rate == "1" { 3 } else { 2 }) {
        assert!(bodies.insert(path, bytes).is_none());
    }
    let logs =
        ExportLogsServiceRequest::decode(bodies.remove("/v1/logs").unwrap().as_slice()).unwrap();
    let mut metrics =
        ExportMetricsServiceRequest::decode(bodies.remove("/v1/metrics").unwrap().as_slice())
            .unwrap();
    let mut traces = bodies
        .remove("/v1/traces")
        .map(|bytes| ExportTraceServiceRequest::decode(bytes.as_slice()).unwrap());
    assert!(bodies.is_empty());
    assert_eq!(traces.is_some(), rate == "1");

    // Check generated clock invariants before clearing them. The source times
    // in V1 logs and spans are supplied by the producer and must match exactly.
    let mut window = None;
    let mut clear_window = |start: &mut u64, end: &mut u64| {
        assert!(*start > 0 && *start <= *end);
        let pair = (*start, *end);
        assert_eq!(*window.get_or_insert(pair), pair);
        *start = 0;
        *end = 0;
    };
    for resource in &mut metrics.resource_metrics {
        for scope in &mut resource.scope_metrics {
            for m in &mut scope.metrics {
                match m.data.as_mut().unwrap() {
                    metric::Data::Gauge(g) => {
                        for p in &mut g.data_points {
                            assert_eq!(p.start_time_unix_nano, 0);
                            assert!(p.time_unix_nano > 0);
                            p.time_unix_nano = 0;
                        }
                    }
                    metric::Data::Sum(s) => {
                        for p in &mut s.data_points {
                            clear_window(&mut p.start_time_unix_nano, &mut p.time_unix_nano);
                        }
                    }
                    metric::Data::Histogram(h) => {
                        for p in &mut h.data_points {
                            clear_window(&mut p.start_time_unix_nano, &mut p.time_unix_nano);
                        }
                    }
                    _ => panic!("unexpected metric type"),
                }
            }
        }
    }
    let mut trace_ids = HashSet::new();
    let mut span_ids = HashSet::new();
    if let Some(request) = &mut traces {
        for span in request
            .resource_spans
            .iter_mut()
            .flat_map(|r| &mut r.scope_spans)
            .flat_map(|s| &mut s.spans)
        {
            assert_eq!(span.trace_id.len(), 16);
            assert_eq!(span.span_id.len(), 8);
            assert_ne!(span.trace_id, [0; 16]);
            assert_ne!(span.span_id, [0; 8]);
            assert!(trace_ids.insert(std::mem::take(&mut span.trace_id)));
            assert!(span_ids.insert(std::mem::take(&mut span.span_id)));
        }
    }
    Signals {
        logs,
        metrics,
        traces,
    }
}

fn compare(rate: &str, input: &str) -> Signals {
    let actual = normalized(OsStr::new(BUILT), rate, input);
    if let Some(reference) = std::env::var_os("ROSKVA_REFERENCE_AGENT") {
        assert_eq!(
            actual,
            normalized(&reference, rate, input),
            "reference mismatch at rate {rate}"
        );
    }
    actual
}

#[test]
fn protocol_v1_preserves_all_unsampled_signals() {
    let full = compare("1", V1);
    let mut zero = compare("0", V1);
    let logs = &full.logs.resource_logs[0].scope_logs[0].log_records;
    assert_eq!(logs.len(), 1);
    assert_eq!(logs[0].observed_time_unix_nano, 1_700_000_000_000_000_000);
    assert_eq!(
        attribute(&logs[0].attributes, "ros2.source_stamp_ns"),
        &Value::IntValue(-5)
    );
    assert_eq!(zero.logs, full.logs);

    let spans = &full.traces.unwrap().resource_spans[0].scope_spans[0].spans;
    assert_eq!(spans.len(), 4);
    assert_eq!(spans[0].name, "/wheel/step");
    assert_eq!(
        spans[0].end_time_unix_nano - spans[0].start_time_unix_nano,
        30
    );
    for (span, id, missed) in [(&spans[1], "001", false), (&spans[2], "002", true)] {
        assert_eq!(
            attribute(&span.attributes, "ros2.invocation"),
            &Value::StringValue(id.into())
        );
        assert_eq!(
            attribute(&span.attributes, "ros2.timer.deadline_missed"),
            &Value::BoolValue(missed)
        );
    }
    assert!(
        !spans[3]
            .attributes
            .iter()
            .any(|a| a.key.starts_with("ros2.timer."))
    );

    let events = counters(&mut zero.metrics.resource_metrics[0].scope_metrics[0].metrics);
    assert_eq!(reason(events, "timer_schedule_unavailable").1, 1);
    assert_eq!(reason(events, "producer_queue_full").1, 2);
    let (index, n) = reason(events, "sampled_out");
    assert_eq!(n, 4);
    // This counter is the sole expected metric difference between sampling policies.
    events.data_points.remove(index);
    assert_eq!(zero.metrics, full.metrics);
}

#[test]
fn duplicate_pair_and_timer_overflow_do_not_add_timing_samples() {
    let mut input = V1.to_owned();
    for line in V1.lines().filter(|l| l.contains(r#""type":"service""#)) {
        input.push_str(line);
        input.push('\n');
    }
    let timer = V1
        .lines()
        .find(|l| l.contains(r#""invocation":"001""#))
        .unwrap();
    input.push_str(&timer.replace(
        r#""start_delay_ns":2000000"#,
        r#""start_delay_ns":18446744073709551615"#,
    ));
    input.push('\n');
    let mut result = compare("1", &input);
    let metrics = &mut result.metrics.resource_metrics[0].scope_metrics[0].metrics;
    let events = counters(metrics);
    assert_eq!(reason(events, "service_duplicate").1, 2);
    assert_eq!(reason(events, "invalid_timer_timing").1, 1);
    let spans = &result.traces.unwrap().resource_spans[0].scope_spans[0].spans;
    assert_eq!(spans.len(), 5);
    for (name, count) in [
        ("ros2.service.round_trip.duration", 1),
        ("ros2.timer.release_to_finish", 2),
        ("ros2.callback.duration", 4),
    ] {
        let m = metrics.iter().find(|m| m.name == name).unwrap();
        let Some(metric::Data::Histogram(h)) = &m.data else {
            panic!("missing histogram {name}")
        };
        assert_eq!(h.data_points.iter().map(|p| p.count).sum::<u64>(), count);
    }
}

#[cfg(unix)]
#[test]
fn live_shutdown_has_one_budget_for_all_stalled_signals() {
    struct Agent(std::process::Child);
    impl Drop for Agent {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
    let server = TcpListener::bind("127.0.0.1:0").unwrap();
    let token = "test-producer-token";
    let mut process = Agent(
        agent(
            OsStr::new(BUILT),
            "serve",
            format!("http://{}", server.local_addr().unwrap()),
            "1",
        )
        .env("ROSKVA_TOKEN", token)
        .env("ROSKVA_PORT", "0")
        .stderr(Stdio::piped())
        .spawn()
        .unwrap(),
    );
    let mut stderr = BufReader::new(process.0.stderr.take().unwrap());
    let mut ready = String::new();
    stderr.read_line(&mut ready).unwrap();
    let address = ready
        .strip_prefix("listening on ")
        .unwrap()
        .split_once(';')
        .unwrap()
        .0;
    let mut producer = TcpStream::connect(address).unwrap();
    producer
        .set_read_timeout(Some(Duration::from_secs(3)))
        .unwrap();
    writeln!(producer, "{token}").unwrap();
    let mut ok = [0; 3];
    producer.read_exact(&mut ok).unwrap();
    assert_eq!(&ok, b"OK\n");
    producer.write_all(V1.as_bytes()).unwrap();

    // Leave the first requests and all retries unanswered on every route.
    let blocked: BTreeMap<_, _> = (0..3)
        .map(|_| {
            let (peer, path, _) = receive(&server);
            (path, peer)
        })
        .collect();
    assert_eq!(blocked.len(), 3);
    let start = Instant::now();
    // Minimal build images provide kill as a shell builtin only.
    assert!(
        Command::new("/bin/sh")
            .args(["-c", r#"kill -TERM "$1""#, "sh"])
            .arg(process.0.id().to_string())
            .status()
            .unwrap()
            .success()
    );
    while process.0.try_wait().unwrap().is_none() {
        assert!(
            start.elapsed() < Duration::from_secs(8),
            "shared five-second budget exceeded"
        );
        thread::sleep(Duration::from_millis(20));
    }
    assert_eq!(process.0.wait().unwrap().code(), Some(1));
    let mut report = String::new();
    stderr.read_to_string(&mut report).unwrap();
    assert!(
        report.contains("export flush deadline expired; pending items:"),
        "{report}"
    );
    drop(blocked);
}
