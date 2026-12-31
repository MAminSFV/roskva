// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! One complete observer poll. Freshness is derived at read time, even when
//! no further frames arrive. Keep this bounded snapshot separate from the
//! agent's cumulative series so a retired wildcard cannot leave a live row.
use super::{attr, now_ns};
use crate::input::ProfilePoll;
use opentelemetry_proto::tonic::metrics::v1::{
    Gauge, Metric, NumberDataPoint, metric::Data, number_data_point::Value,
};
use roskva_profile::profile::{PresenceState, STALE_CODE, STALE_INTERVALS};
use serde_json::json;
use std::time::{Duration, Instant};

pub(super) struct Observation {
    poll: ProfilePoll,
    received: Instant,
    age_at_receipt: Duration,
}

struct View<'a> {
    poll: &'a ProfilePoll,
    age: Duration,
    fresh: bool,
    stamp: u64,
}

impl Observation {
    pub(super) fn logs_enabled(&self) -> bool {
        self.poll.logs_enabled
    }

    pub(super) fn receive(poll: ProfilePoll) -> Self {
        Self::at(poll, Instant::now(), now_ns())
    }

    fn at(poll: ProfilePoll, received: Instant, unix_ns: u64) -> Self {
        // Producer and agent run on the same host. Account for queue time once,
        // then advance on the monotonic clock regardless of later clock changes.
        let age_at_receipt = Duration::from_nanos(unix_ns.abs_diff(poll.observed_unix_ns));
        Self {
            poll,
            received,
            age_at_receipt,
        }
    }

    fn view(&self, now: Instant) -> View<'_> {
        let age = self
            .age_at_receipt
            .saturating_add(now.saturating_duration_since(self.received));
        let deadline = self.poll.interval_ns * u64::from(STALE_INTERVALS);
        let fresh = age < Duration::from_nanos(deadline);
        View {
            poll: &self.poll,
            age,
            fresh,
            stamp: self.poll.observed_unix_ns + if fresh { 0 } else { deadline },
        }
    }

    pub(super) fn status(&self) -> serde_json::Value {
        self.view(Instant::now()).status()
    }

    pub(super) fn append_metrics(&self, metrics: &mut Vec<Metric>) {
        self.view(Instant::now()).append_metrics(metrics)
    }
}

pub(super) fn seconds(ns: u64) -> Value {
    Value::AsDouble(Duration::from_nanos(ns).as_secs_f64())
}

impl View<'_> {
    fn available(&self) -> bool {
        self.fresh && self.poll.graph_available
    }

    fn status(&self) -> serde_json::Value {
        let mut status = json!(self.poll);
        status["fresh"] = self.fresh.into();
        status["graph_available"] = self.available().into();
        status["age_ns"] = (self.age.as_nanos().min(u64::MAX as u128) as u64).into();
        if !self.fresh {
            for node in status["nodes"]
                .as_array_mut()
                .expect("serialized node list")
            {
                node["state"] = "stale".into();
                node["instances"] = serde_json::Value::Null;
            }
        }
        status
    }

    fn code(&self, state: PresenceState) -> i64 {
        if self.fresh { state as i64 } else { STALE_CODE }
    }

    fn append_metrics(&self, metrics: &mut Vec<Metric>) {
        let poll = self.poll;
        // Observation time stays fixed between polls. The stale transition
        // is timestamped at the deadline, never at successive export ticks.
        let point = |name: Option<&str>, value, stamp| NumberDataPoint {
            attributes: name.map(|s| attr("ros2.node", s)).into_iter().collect(),
            time_unix_nano: stamp,
            value: Some(value),
            ..Default::default()
        };
        let mut push = |name: &str, unit: &str, data_points: Vec<NumberDataPoint>| {
            if !data_points.is_empty() {
                metrics.push(Metric {
                    name: name.into(),
                    unit: unit.into(),
                    data: Some(Data::Gauge(Gauge { data_points })),
                    ..Default::default()
                });
            }
        };
        let observed = poll.observed_unix_ns;
        for (name, value, stamp) in [
            ("ros2.observer.fresh", self.fresh as i64, self.stamp),
            (
                "ros2.observer.graph_available",
                self.available() as i64,
                self.stamp,
            ),
            (
                "ros2.observer.deferred_nodes",
                poll.deferred_nodes as i64,
                observed,
            ),
            (
                "ros2.observer.logs_enabled",
                poll.logs_enabled as i64,
                observed,
            ),
            (
                "ros2.observer.log_min_severity",
                poll.log_min_severity as i64,
                observed,
            ),
        ] {
            push(name, "1", vec![point(None, Value::AsInt(value), stamp)]);
        }
        for (name, ns) in [
            ("ros2.observer.last_poll", observed),
            ("ros2.observer.poll_interval", poll.interval_ns),
        ] {
            push(name, "s", vec![point(None, seconds(ns), observed)]);
        }
        let mut states = vec![];
        let mut instances = vec![];
        let mut seen = vec![];
        for row in &poll.nodes {
            let name = Some(row.name.as_str());
            states.push(point(name, Value::AsInt(self.code(row.state)), self.stamp));
            if self.available()
                && let Some(n) = row.instances
            {
                instances.push(point(name, Value::AsInt(n.into()), observed));
            }
            if let Some(ns) = row.last_seen_unix_ns {
                seen.push(point(name, seconds(ns), observed));
            }
        }
        push("ros2.node.presence", "1", states);
        push("ros2.node.instances", "1", instances);
        push("ros2.node.last_seen", "s", seen);
    }
}

#[cfg(test)]
mod tests;
