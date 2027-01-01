// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Bounded cumulative series. Only gauges expire, using the monotonic observation time.
use super::{attr, now_ns};
use opentelemetry_proto::tonic::metrics::v1::*;
use std::{
    collections::BTreeMap,
    time::{Duration, Instant},
};

const DEFAULT_BOUNDS: &[f64] = &[0.00001, 0.0001, 0.001, 0.005, 0.01, 0.05, 0.1, 1.0, 10.0];
// Retain the original boundaries. Concentrate the extra resolution around short
// callbacks, without increasing the cost of every topic and service histogram.
const CALLBACK_BOUNDS: &[f64] = &[
    0.00001, 0.0001, 0.00015, 0.0002, 0.00025, 0.000275, 0.0003, 0.000325, 0.00035, 0.0004, 0.0005,
    0.00075, 0.001, 0.005, 0.01, 0.05, 0.1, 1.0, 10.0,
];
const TIMER_BOUNDS: &[f64] = &[
    0.00001, 0.00005, 0.0001, 0.00015, 0.0002, 0.00025, 0.0003, 0.0004, 0.0005, 0.00075, 0.001,
    0.0015, 0.002, 0.0025, 0.005, 0.0075, 0.01, 0.015, 0.02, 0.05, 0.1, 1.0, 10.0,
];
fn bounds(name: &str) -> &'static [f64] {
    match name {
        "ros2.callback.duration" => CALLBACK_BOUNDS,
        "ros2.timer.start_delay" | "ros2.timer.release_to_finish" => TIMER_BOUNDS,
        _ => DEFAULT_BOUNDS,
    }
}

const MAX_SERIES: usize = 512;
pub(super) type Labels = Vec<(&'static str, String)>;
#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
struct Series(&'static str, Labels);
enum Reading {
    Gauge(number_data_point::Value, u64, Instant),
    Count(u64),
    Histogram {
        buckets: Vec<u64>,
        sum: f64,
        count: u64,
    },
}

pub(super) struct Metrics {
    series: BTreeMap<Series, Reading>,
    overflow: u64,
    since: u64,
}

impl Metrics {
    pub(super) fn new() -> Self {
        let mut state = Self {
            series: BTreeMap::new(),
            overflow: 0,
            since: now_ns(),
        };
        // Reserve these series even at capacity. Grafana's increase() needs
        // a zero sample before the first isolated loss for each reason.
        state.reserve_health([
            "input_full",
            "producer_queue_full",
            "producer_invalid_record",
            "native_capture_loss",
            "log_buffer_full",
            "span_buffer_full",
            "export_failed",
            "export_partial",
        ]);
        state
    }

    pub(super) fn reserve_health(&mut self, reasons: impl IntoIterator<Item = &'static str>) {
        for reason in reasons {
            self.count("ros2.collection.events", vec![("reason", reason.into())], 0);
        }
    }

    fn slot(
        &mut self,
        name: &'static str,
        labels: Labels,
        initial: Reading,
    ) -> Option<&mut Reading> {
        let series = Series(name, labels);
        if !self.series.contains_key(&series)
            && (self.series.len() >= MAX_SERIES || series.1.iter().any(|(_, v)| v.len() > 256))
        {
            self.overflow = self.overflow.saturating_add(1);
            return None;
        }
        Some(self.series.entry(series).or_insert(initial))
    }

    pub(super) fn gauge(&mut self, name: &'static str, labels: Labels, value: u32) {
        self.set_gauge(name, labels, number_data_point::Value::AsInt(value.into()));
    }

    fn set_gauge(&mut self, name: &'static str, labels: Labels, value: number_data_point::Value) {
        let now = Instant::now();
        if let Some(slot) = self.slot(name, labels, Reading::Gauge(value, 0, now)) {
            *slot = Reading::Gauge(value, now_ns(), now);
        }
    }

    pub(super) fn topic_receipt(&mut self, labels: Labels, receipt: Option<u64>) {
        const NAME: &str = "ros2.topic.last_receipt";
        if let Some(ns) = receipt {
            self.set_gauge(NAME, labels, super::observation::seconds(ns));
        } else if let Some(Reading::Gauge(_, stamp, updated)) =
            self.series.get_mut(&Series(NAME, labels))
        {
            // A quiet but still observed topic retains its last known receipt.
            // The sample time advances on actual coverage reports only.
            *stamp = now_ns();
            *updated = Instant::now();
        }
    }

    pub(super) fn count(&mut self, name: &'static str, labels: Labels, amount: u64) {
        if let Some(Reading::Count(value)) = self.slot(name, labels, Reading::Count(0)) {
            *value = value.saturating_add(amount);
        }
    }

    pub(super) fn record(&mut self, name: &'static str, labels: Labels, ns: u64) {
        if let Some(Reading::Histogram {
            buckets,
            sum,
            count,
        }) = self.slot(
            name,
            labels,
            Reading::Histogram {
                buckets: Vec::new(),
                sum: 0.0,
                count: 0,
            },
        ) {
            let seconds = ns as f64 / 1e9;
            let limits = bounds(name);
            if buckets.is_empty() {
                buckets.resize(limits.len() + 1, 0);
            }
            let bucket = limits.partition_point(|bound| *bound < seconds);
            buckets[bucket] += 1;
            *count += 1;
            *sum += seconds;
        }
    }

    pub(super) fn health(&mut self, reason: &str, amount: u64) {
        if amount > 0 {
            self.count(
                "ros2.collection.events",
                vec![("reason", reason.into())],
                amount,
            );
        }
    }

    pub(super) fn local_health(&self) -> serde_json::Value {
        let mut counts = serde_json::Map::new();
        for (Series(name, labels), reading) in &self.series {
            if *name == "ros2.collection.events"
                && let Reading::Count(n) = reading
                && *n > 0
                && let [("reason", reason)] = labels.as_slice()
                && matches!(
                    reason.as_str(),
                    "input_full"
                        | "invalid_timer_timing"
                        | "timer_schedule_unavailable"
                        | "invalid_input"
                        | "producer_disconnected"
                        | "producer_connection_gap"
                        | "producer_uncertain_delivery"
                        | "producer_queue_full"
                        | "producer_invalid_record"
                        | "profile_available"
                        | "profile_deferred"
                        | "profile_log_accepted"
                        | "profile_log_filtered"
                        | "profile_log_unclassified"
                        | "native_capture_loss"
                        | "export_failed"
                        | "export_partial"
                        | "log_buffer_full"
                        | "span_buffer_full"
                        | "sampled_out"
                        | "unplaced_span"
                        | "service_capacity"
                        | "service_clock"
                        | "service_expired"
                        | "service_conflict"
                        | "invalid_identity"
                        | "id_failure"
                )
            {
                counts.insert(reason.clone(), (*n).into());
            }
        }
        counts.insert("metric_series_overflow".into(), self.overflow.into());
        counts.into()
    }

    pub(super) fn expire(&mut self, now: Instant) {
        self.series.retain(|_, reading| {
            !matches!(reading, Reading::Gauge(_, _, observed)
                if now.saturating_duration_since(*observed) >= Duration::from_secs(roskva_profile::GAUGE_TTL_SECONDS))
        });
    }

    pub(super) fn snapshot(&self) -> Vec<Metric> {
        let now = now_ns();
        let mut metrics = BTreeMap::new();
        let overflow = Reading::Count(self.overflow);
        let key = Series("ros2.collection.series_overflow", vec![]);
        for (Series(name, labels), reading) in
            self.series.iter().chain(std::iter::once((&key, &overflow)))
        {
            let attributes = labels.iter().map(|(k, v)| attr(k, v)).collect();
            let unit = if matches!(reading, Reading::Histogram { .. })
                || *name == "ros2.topic.last_receipt"
            {
                "s"
            } else {
                "1"
            };
            let data = metrics.entry(name).or_insert_with(|| Metric {
                name: name.to_string(),
                unit: unit.into(),
                ..Default::default()
            });
            let temp = AggregationTemporality::Cumulative as i32;
            match reading {
                Reading::Gauge(value, time, _) => {
                    // Retain the actual observation time. Never refresh a stale snapshot on export.
                    let metric::Data::Gauge(g) = data
                        .data
                        .get_or_insert_with(|| metric::Data::Gauge(Gauge::default()))
                    else {
                        unreachable!()
                    };
                    g.data_points.push(NumberDataPoint {
                        attributes,
                        time_unix_nano: *time,
                        value: Some(*value),
                        ..Default::default()
                    });
                }
                Reading::Count(value) => {
                    let metric::Data::Sum(s) = data.data.get_or_insert_with(|| {
                        metric::Data::Sum(Sum {
                            is_monotonic: true,
                            aggregation_temporality: temp,
                            ..Default::default()
                        })
                    }) else {
                        unreachable!()
                    };
                    s.data_points.push(NumberDataPoint {
                        attributes,
                        start_time_unix_nano: self.since,
                        time_unix_nano: now,
                        value: Some(number_data_point::Value::AsInt(
                            (*value).min(i64::MAX as u64) as i64,
                        )),
                        ..Default::default()
                    });
                }
                Reading::Histogram {
                    buckets,
                    sum,
                    count,
                } => {
                    let metric::Data::Histogram(h) = data.data.get_or_insert_with(|| {
                        metric::Data::Histogram(Histogram {
                            aggregation_temporality: temp,
                            ..Default::default()
                        })
                    }) else {
                        unreachable!()
                    };
                    h.data_points.push(HistogramDataPoint {
                        attributes,
                        start_time_unix_nano: self.since,
                        time_unix_nano: now,
                        count: *count,
                        sum: Some(*sum),
                        bucket_counts: buckets.to_vec(),
                        explicit_bounds: bounds(name).to_vec(),
                        ..Default::default()
                    });
                }
            }
        }
        metrics.into_values().filter(|m| m.data.is_some()).collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn snapshots_do_not_extend_gauge_lifetime_or_retimestamp_observations() {
        let mut metrics = Metrics::new();
        metrics.gauge("ros2.graph.nodes", vec![], 4);
        let key = Series("ros2.graph.nodes", vec![]);
        let Reading::Gauge(_, stamp, observed) = metrics.series[&key] else {
            panic!()
        };
        let deadline = observed + Duration::from_secs(30);
        metrics.expire(deadline - Duration::from_nanos(1));
        let snapshot = metrics.snapshot();
        let graph = snapshot.iter().find(|m| m.name == key.0).unwrap();
        let Some(metric::Data::Gauge(g)) = &graph.data else {
            panic!()
        };
        assert_eq!(g.data_points[0].time_unix_nano, stamp);
        metrics.expire(deadline);
        assert!(!metrics.series.contains_key(&key));
        assert_eq!(metrics.series.len(), 8);
    }

    #[test]
    fn label_limit_is_in_bytes_and_counters_saturate_on_export() {
        let mut metrics = Metrics::new();
        let exact = "Δ".repeat(128);
        metrics.health(&exact, u64::MAX);
        metrics.health(&exact, 1);
        metrics.health(&format!("{exact}a"), 1);
        assert_eq!(metrics.overflow, 1);
        let snapshot = metrics.snapshot();
        let events = snapshot
            .iter()
            .find(|m| m.name == "ros2.collection.events")
            .unwrap();
        let Some(metric::Data::Sum(sum)) = &events.data else {
            panic!()
        };
        assert_eq!(sum.data_points.len(), 9);
        let point = sum
            .data_points
            .iter()
            .find(|p| p.attributes == [attr("reason", &exact)])
            .unwrap();
        assert_eq!(point.value, Some(number_data_point::Value::AsInt(i64::MAX)));
    }
}
