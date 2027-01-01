// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use super::*;
use opentelemetry_proto::tonic::metrics::v1::{metric::Data, number_data_point};

fn reading<'a>(metrics: &'a [Metric], name: &str) -> &'a Data {
    metrics
        .iter()
        .find(|m| m.name == name)
        .unwrap_or_else(|| panic!("missing {name}"))
        .data
        .as_ref()
        .unwrap()
}

#[test]
fn monitored_losses_have_a_zero_baseline_before_the_first_burst() {
    let mut state = Telemetry::new(1.0);
    let mut since = None;
    for expected in [0, 7, 7] {
        let metrics = state.drain(true).metrics.unwrap();
        let Data::Sum(sum) = reading(&metrics, "ros2.collection.events") else {
            panic!("expected sum")
        };
        assert!(sum.is_monotonic);
        assert_eq!(sum.data_points.len(), 8);
        for reason in [
            "input_full",
            "producer_queue_full",
            "producer_invalid_record",
            "native_capture_loss",
            "log_buffer_full",
            "span_buffer_full",
            "export_failed",
            "export_partial",
        ] {
            let point = sum
                .data_points
                .iter()
                .find(|p| p.attributes == [attr("reason", reason)])
                .unwrap();
            let value = if reason == "producer_queue_full" {
                expected
            } else {
                0
            };
            assert_eq!(point.value, Some(number_data_point::Value::AsInt(value)));
            assert!(point.start_time_unix_nano > 0);
            assert_eq!(
                point.start_time_unix_nano,
                *since.get_or_insert(point.start_time_unix_nano)
            );
        }
        if expected == 0 {
            state.health("producer_queue_full", 7)
        }
    }
}

fn timer_event(delay: u64, budget: Option<u64>) -> Event {
    serde_json::from_value(serde_json::json!({
        "type":"callback", "runtime":"rclpy", "boundary":"invoke", "kind":"timer",
        "entity":"timer#1", "process":"7-ab", "invocation":"1", "duration_ns":300000,
        "start_unix_ns":100, "outcome":"ok",
        "timer":{"start_delay_ns":delay, "deadline_ns":budget}
    }))
    .unwrap()
}

#[test]
fn deadlines_include_start_delay_even_without_spans() {
    let mut state = Telemetry::new(0.0);
    state.ingest(timer_event(700_000, Some(1_000_000)));
    state.ingest(timer_event(700_001, Some(1_000_000)));
    state.ingest(timer_event(800_000, None));
    state.ingest(timer_event(u64::MAX, Some(1)));
    assert!(state.spans.is_empty());
    assert_eq!(state.local_health()["invalid_timer_timing"], 1);
    let metrics = state.metrics.snapshot();
    for (name, n) in [
        ("ros2.timer.deadline_checks", 2),
        ("ros2.timer.deadline_misses", 1),
    ] {
        let Data::Sum(s) = reading(&metrics, name) else {
            panic!()
        };
        assert_eq!(
            s.data_points[0].value,
            Some(number_data_point::Value::AsInt(n))
        );
    }
    for (name, n) in [
        ("ros2.timer.start_delay", 3),
        ("ros2.timer.release_to_finish", 3),
        ("ros2.callback.duration", 4),
    ] {
        let Data::Histogram(h) = reading(&metrics, name) else {
            panic!()
        };
        let p = &h.data_points[0];
        assert_eq!(p.count, n);
        assert_eq!(p.bucket_counts.len(), p.explicit_bounds.len() + 1);
        assert_eq!(p.bucket_counts.iter().sum::<u64>(), n);
    }
}

#[test]
fn timer_spans_preserve_exact_deadline_outcome() {
    let mut state = Telemetry::new(1.0);
    state.ingest(timer_event(700_001, Some(1_000_000)));
    let attrs = &state.spans[0].attributes;
    assert!(attrs.contains(&typed_attr(
        "ros2.timer.deadline_missed",
        Value::BoolValue(true)
    )));
    assert!(attrs.contains(&typed_attr(
        "ros2.timer.release_to_finish_ns",
        Value::IntValue(1_000_001)
    )));
}

#[test]
fn callback_histogram_preserves_submillisecond_resolution() {
    let mut state = Telemetry::new(1.0);
    for ns in [275_000, 275_001, 300_000, 300_001, 11_000_000_000] {
        state.metrics.record("ros2.callback.duration", vec![], ns);
    }
    let metrics = state.metrics.snapshot();
    let Data::Histogram(h) = reading(&metrics, "ros2.callback.duration") else {
        panic!()
    };
    let p = &h.data_points[0];
    let i = p
        .explicit_bounds
        .iter()
        .position(|b| *b == 0.000275)
        .unwrap();
    assert_eq!(&p.explicit_bounds[i..i + 3], &[0.000275, 0.0003, 0.000325]);
    assert_eq!(&p.bucket_counts[i..i + 3], &[1, 2, 1]);
    assert_eq!(p.bucket_counts.last(), Some(&1));
    for name in [
        "ros2.topic.observed.gap",
        "ros2.service.round_trip.duration",
    ] {
        state.metrics.record(name, vec![], 10);
        let metrics = state.metrics.snapshot();
        let Data::Histogram(h) = reading(&metrics, name) else {
            panic!()
        };
        assert_eq!(
            h.data_points[0].explicit_bounds,
            [0.00001, 0.0001, 0.001, 0.005, 0.01, 0.05, 0.1, 1.0, 10.0]
        );
    }
}

#[test]
fn local_status_reports_only_known_profile_counters() {
    let mut state = Telemetry::new(1.0);
    for reason in [
        "profile_available",
        "profile_deferred",
        "profile_log_accepted",
        "profile_log_filtered",
        "profile_log_unclassified",
        "profile_log_filtered.private",
    ] {
        state.health(reason, 1);
    }
    state.health("profile_log_filtered", 2);
    assert_eq!(
        state.local_health(),
        serde_json::json!({
            "metric_series_overflow": 0,
            "profile_available": 1,
            "profile_deferred": 1,
            "profile_log_accepted": 1,
            "profile_log_filtered": 3,
            "profile_log_unclassified": 1
        })
    );
}

#[test]
fn churn_bounds_metric_series_and_reports_overflow() {
    let mut state = Telemetry::new(1.0);
    for id in 0..1024 {
        state.ingest(Event::Topic {
            topic: format!("/wheel/{id}"),
            count: 1,
            gap_ns: Some(100),
            receipt_unix_ns: None,
            visible: Some(1),
            matched: Some(1),
            coverage: "full".into(),
        });
    }
    // Eight reserved series and five updates per topic. Only new series overflow.
    let refused = 8 + 1024 * 5 - 512;
    assert_eq!(state.local_health()["metric_series_overflow"], refused);
    let topic = vec![("ros2.topic", "/wheel/0".into())];
    state
        .metrics
        .count("ros2.topic.observed.messages", topic, 1);
    let metrics = state.metrics.snapshot();
    let points: usize = metrics
        .iter()
        .map(|m| match m.data.as_ref().unwrap() {
            Data::Gauge(g) => g.data_points.len(),
            Data::Sum(s) => s.data_points.len(),
            Data::Histogram(h) => h.data_points.len(),
            _ => panic!("unexpected metric"),
        })
        .sum();
    assert_eq!(points, 512 + 1); // Overflow itself uses no slot.
    let Data::Sum(messages) = reading(&metrics, "ros2.topic.observed.messages") else {
        panic!()
    };
    let wheel = messages
        .data_points
        .iter()
        .find(|p| p.attributes == [attr("ros2.topic", "/wheel/0")])
        .unwrap();
    assert_eq!(wheel.value, Some(number_data_point::Value::AsInt(2)));
    let Data::Sum(overflow) = reading(&metrics, "ros2.collection.series_overflow") else {
        panic!()
    };
    assert_eq!(
        overflow.data_points[0].value,
        Some(number_data_point::Value::AsInt(refused))
    );
}

#[test]
fn expired_graph_observations_vacate_slots() {
    let mut state = Telemetry::new(1.0);
    state.ingest(Event::Graph {
        nodes: 3,
        publishers: 4,
        subscriptions: 5,
    });
    state.expire(Instant::now() + Duration::from_secs(31));
    assert!(
        !state
            .metrics
            .snapshot()
            .iter()
            .any(|m| m.name.starts_with("ros2.graph."))
    );
}

fn log_event(line: u32) -> Event {
    Event::Log {
        body: "wheel".into(),
        logger: "control".into(),
        severity: 20,
        stamp_ns: -1,
        observed_unix_ns: Some(101),
        clock: "unknown".into(),
        file: String::new(),
        function: String::new(),
        line,
    }
}

#[test]
fn either_signal_triggers_a_single_drain_of_both_at_128() {
    for logs_first in [true, false] {
        let mut state = Telemetry::new(1.0);
        for i in 1..128 {
            state.ingest(log_event(i));
            state.ingest(timer_event(0, None));
        }
        assert!(!state.should_flush());
        state.ingest(if logs_first {
            log_event(128)
        } else {
            timer_event(0, None)
        });
        assert!(state.should_flush());
        let batch = state.drain(false);
        let expected = if logs_first { (128, 127) } else { (127, 128) };
        assert_eq!((batch.logs.len(), batch.spans.len()), expected);
        assert!(batch.metrics.is_none());
        assert!(!state.should_flush());
        let next = state.drain(true);
        assert!(next.logs.is_empty() && next.spans.is_empty());
        let metrics = next.metrics.unwrap();
        let Data::Histogram(h) = reading(&metrics, "ros2.callback.duration") else {
            panic!()
        };
        assert_eq!(h.data_points[0].count, expected.1 as u64);
    }
}

#[test]
fn pending_caps_preserve_metrics_and_accept_records_after_drain() {
    let mut state = Telemetry::new(1.0);
    for i in 1..=513 {
        state.ingest(log_event(i));
        state.ingest(timer_event(0, None));
    }
    assert_eq!(state.local_health()["log_buffer_full"], 1);
    assert_eq!(state.local_health()["span_buffer_full"], 1);
    let batch = state.drain(true);
    assert_eq!((batch.logs.len(), batch.spans.len()), (512, 512));
    assert!(
        batch.logs[511]
            .attributes
            .contains(&typed_attr("code.line.number", Value::IntValue(512)))
    );
    state.ingest(log_event(514));
    state.ingest(timer_event(0, None));
    let next = state.drain(true);
    assert_eq!((next.logs.len(), next.spans.len()), (1, 1));
    for (metrics, expected) in [(batch.metrics.unwrap(), 513), (next.metrics.unwrap(), 514)] {
        let Data::Histogram(h) = reading(&metrics, "ros2.callback.duration") else {
            panic!()
        };
        assert_eq!(h.data_points[0].count, expected);
    }
}

#[test]
fn invalid_timer_budgets_and_signed_overflow_never_claim_a_check() {
    let mut state = Telemetry::new(1.0);
    let limit = i64::MAX as u64;
    state.ingest(timer_event(0, Some(0)));
    state.ingest(timer_event(0, Some(limit + 1)));
    state.ingest(timer_event(limit - 299_999, Some(limit)));
    state.ingest(timer_event(limit - 300_000, Some(limit)));
    let batch = state.drain(true);
    assert_eq!(state.local_health()["invalid_timer_timing"], 3);
    assert_eq!(batch.spans.len(), 4);
    for span in &batch.spans[..3] {
        assert!(
            !span
                .attributes
                .iter()
                .any(|a| a.key.starts_with("ros2.timer.deadline"))
        );
    }
    assert!(batch.spans[3].attributes.contains(&typed_attr(
        "ros2.timer.deadline_missed",
        Value::BoolValue(false)
    )));
    let metrics = batch.metrics.unwrap();
    let Data::Sum(checks) = reading(&metrics, "ros2.timer.deadline_checks") else {
        panic!()
    };
    assert_eq!(
        checks.data_points[0].value,
        Some(number_data_point::Value::AsInt(1))
    );
}
