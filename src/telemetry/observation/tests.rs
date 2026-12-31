// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use super::*;
use roskva_profile::profile::{MAX_NODES, NodeObservation};

const POLL: u64 = 1_800_000_000_000_000_000;
const INTERVAL: u64 = 100_000_000;

fn poll() -> ProfilePoll {
    ProfilePoll {
        observed_unix_ns: POLL,
        interval_ns: INTERVAL,
        graph_available: true,
        deferred_nodes: 0,
        logs_enabled: false,
        log_min_severity: 0,
        nodes: vec![NodeObservation {
            name: "/lab/planner".into(),
            state: PresenceState::Missing,
            instances: Some(0),
            last_seen_unix_ns: Some(POLL - 2 * INTERVAL),
        }],
    }
}

fn gauge<'a>(metrics: &'a [Metric], name: &str) -> &'a [NumberDataPoint] {
    let Some(metric) = metrics.iter().find(|metric| metric.name == name) else {
        return &[];
    };
    let Some(Data::Gauge(gauge)) = &metric.data else {
        panic!("expected gauge for {name}")
    };
    &gauge.data_points
}

#[test]
fn missing_becomes_stale_at_exact_deadline_in_status_and_export() {
    let received = Instant::now();
    let delay = INTERVAL / 2;
    let obs = Observation::at(poll(), received, POLL + delay);
    let deadline = 3 * INTERVAL;
    for age in [
        deadline - 1,
        deadline,
        deadline + 1,
        deadline + 60_000_000_000,
    ] {
        let view = obs.view(received + Duration::from_nanos(age - delay));
        let fresh = age < deadline;
        let status = view.status();
        assert_eq!(status["age_ns"], age);
        assert_eq!(status["fresh"], fresh);
        assert_eq!(status["graph_available"], fresh);
        let row = &status["nodes"][0];
        assert_eq!(row["state"], if fresh { "missing" } else { "stale" });
        assert_eq!(row["instances"].is_null(), !fresh);
        assert_eq!(row["last_seen_unix_ns"], POLL - 2 * INTERVAL);
        let mut metrics = vec![];
        view.append_metrics(&mut metrics);
        let state = &gauge(&metrics, "ros2.node.presence")[0];
        assert_eq!(state.value, Some(Value::AsInt(if fresh { 4 } else { 5 })));
        assert_eq!(
            state.time_unix_nano,
            if fresh { POLL } else { POLL + deadline }
        );
        assert_eq!(gauge(&metrics, "ros2.node.instances").is_empty(), !fresh);
        for name in ["ros2.observer.fresh", "ros2.observer.graph_available"] {
            assert_eq!(
                gauge(&metrics, name)[0].value,
                Some(Value::AsInt(fresh as i64))
            );
        }
        for name in [
            "ros2.observer.last_poll",
            "ros2.observer.poll_interval",
            "ros2.node.last_seen",
        ] {
            assert_eq!(gauge(&metrics, name)[0].time_unix_nano, POLL);
            assert_eq!(metrics.iter().find(|m| m.name == name).unwrap().unit, "s");
        }
    }
}

#[test]
fn a_delayed_or_clock_skewed_poll_cannot_restore_freshness() {
    let now = Instant::now();
    for wall in [POLL - 3 * INTERVAL, POLL + 3 * INTERVAL] {
        let obs = Observation::at(poll(), now, wall);
        assert!(!obs.view(now).fresh);
    }
}

#[test]
fn latest_snapshot_replaces_all_rows_even_when_cumulative_series_are_full() {
    use crate::{input::Event, telemetry::Telemetry};

    let mut state = Telemetry::new(1.0);
    for n in 0..600 {
        state.health(&format!("other_{n}"), 1);
    }
    let overflow = state.local_health()["metric_series_overflow"].clone();
    let mut full = poll();
    full.observed_unix_ns = now_ns();
    full.interval_ns = 20_000_000_000;
    full.nodes = (0..MAX_NODES)
        .map(|i| NodeObservation {
            name: format!("/robot/n{i}"),
            state: PresenceState::Visible,
            instances: Some(1),
            last_seen_unix_ns: Some(full.observed_unix_ns),
        })
        .collect();
    state.ingest(Event::ProfilePoll(full));
    let metrics = state.drain(true).metrics.unwrap();
    for key in [
        "ros2.node.presence",
        "ros2.node.instances",
        "ros2.node.last_seen",
    ] {
        assert_eq!(gauge(&metrics, key).len(), MAX_NODES);
    }
    let mut empty = poll();
    empty.nodes.clear();
    state.ingest(Event::ProfilePoll(empty));
    let metrics = state.drain(true).metrics.unwrap();
    assert!(
        !metrics
            .iter()
            .any(|metric| metric.name.starts_with("ros2.node."))
    );
    assert_eq!(state.local_health()["metric_series_overflow"], overflow);
}

#[test]
fn profile_log_decisions_start_at_zero_and_survive_policy_changes() {
    use crate::{input::Event, telemetry::Telemetry};
    let mut state = Telemetry::new(1.0);
    let reasons = [
        "profile_log_accepted",
        "profile_log_filtered",
        "profile_log_unclassified",
    ];
    let counters = |metrics: &[Metric]| {
        let events = metrics
            .iter()
            .find(|m| m.name == "ros2.collection.events")
            .unwrap();
        let Some(Data::Sum(sum)) = &events.data else {
            panic!("expected counter")
        };
        reasons.map(|reason| {
            sum.data_points
                .iter()
                .find(|p| p.attributes == [attr("reason", reason)])
                .and_then(|p| p.value)
        })
    };
    let policy = |enabled| {
        Event::ProfilePoll(ProfilePoll {
            logs_enabled: enabled,
            log_min_severity: if enabled { 30 } else { 0 },
            ..poll()
        })
    };
    state.ingest(policy(false));
    assert_eq!(counters(&state.drain(true).metrics.unwrap()), [None; 3]);
    state.ingest(policy(true));
    assert_eq!(
        counters(&state.drain(true).metrics.unwrap()),
        [Some(Value::AsInt(0)); 3]
    );
    for reason in reasons {
        assert!(state.local_health().get(reason).is_none());
        state.health(reason, 1);
    }
    for enabled in [true, false, true] {
        state.ingest(policy(enabled));
        assert_eq!(
            counters(&state.drain(true).metrics.unwrap()),
            [Some(Value::AsInt(1)); 3]
        );
    }
}

#[test]
fn coverage_can_retain_but_never_invent_or_advance_a_receipt() {
    use crate::telemetry::metrics::Metrics;
    let mut metrics = Metrics::new();
    let labels = vec![("ros2.topic", "/scan".into())];
    let key = "ros2.topic.last_receipt";
    metrics.topic_receipt(labels.clone(), None);
    assert!(gauge(&metrics.snapshot(), key).is_empty());
    metrics.topic_receipt(labels.clone(), Some(POLL));
    metrics.topic_receipt(labels, None);
    let snapshot = metrics.snapshot();
    let p = &gauge(&snapshot, key)[0];
    assert_eq!(p.value, Some(seconds(POLL)));
    assert_eq!(p.attributes, vec![attr("ros2.topic", "/scan")]);
    assert_eq!(snapshot.iter().find(|m| m.name == key).unwrap().unit, "s");
    metrics.expire(Instant::now() + Duration::from_secs(30));
    assert!(gauge(&metrics.snapshot(), key).is_empty());
}
