// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
mod metrics;
mod observation;
#[cfg(test)]
mod tests;

use crate::{
    correlation::{Correlator, Result as PairResult, Stamp},
    input::{Event, Kind, TimerTiming},
};
use metrics::{Labels, Metrics};
use opentelemetry_proto::tonic::{
    common::v1::{AnyValue, KeyValue, any_value::Value},
    logs::v1::LogRecord,
    metrics::v1::Metric,
    trace::v1::{Span, Status, span::SpanKind},
};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub fn now_ns() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos() as u64
}

pub fn attr(k: &str, v: impl ToString) -> KeyValue {
    typed_attr(k, Value::StringValue(v.to_string()))
}

fn typed_attr(k: &str, v: Value) -> KeyValue {
    KeyValue {
        key: k.into(),
        value: Some(AnyValue { value: Some(v) }),
        ..Default::default()
    }
}

const FLUSH_AT: usize = 128;
const MAX_PENDING: usize = 512;

/// Pending records are transferred to the encoder once. Periodic and final
/// batches also include a snapshot of the cumulative series.
pub struct Batch {
    pub logs: Vec<LogRecord>,
    pub spans: Vec<Span>,
    pub metrics: Option<Vec<Metric>>,
}

pub struct Telemetry {
    logs: Vec<LogRecord>,
    spans: Vec<Span>,
    metrics: Metrics,
    observation: Option<observation::Observation>,
    pub activity: Option<crate::status::Activity>,
    pairs: Correlator,
    sample_rate: f64,
}

impl Telemetry {
    pub fn new(sample_rate: f64) -> Self {
        Self {
            logs: Vec::new(),
            spans: Vec::new(),
            metrics: Metrics::new(),
            observation: None,
            activity: None,
            pairs: Correlator::new(Duration::from_secs(30), 4096),
            sample_rate,
        }
    }

    pub fn should_flush(&self) -> bool {
        self.logs.len() >= FLUSH_AT || self.spans.len() >= FLUSH_AT
    }

    pub fn drain(&mut self, include_metrics: bool) -> Batch {
        Batch {
            logs: std::mem::take(&mut self.logs),
            spans: std::mem::take(&mut self.spans),
            metrics: include_metrics.then(|| {
                let mut metrics = self.metrics.snapshot();
                if let Some(observation) = &self.observation {
                    observation.append_metrics(&mut metrics);
                }
                metrics
            }),
        }
    }

    pub fn health(&mut self, reason: &str, amount: u64) {
        self.metrics.health(reason, amount);
    }

    pub fn observation_status(&self) -> serde_json::Value {
        self.observation
            .as_ref()
            .map_or(serde_json::Value::Null, observation::Observation::status)
    }

    pub fn local_health(&self) -> serde_json::Value {
        self.metrics.local_health()
    }

    fn timer(
        &mut self,
        labels: &Labels,
        attrs: &mut Vec<KeyValue>,
        timing: TimerTiming,
        elapsed: u64,
    ) {
        let delay = timing.start_delay_ns;
        let Some(finish) = delay.checked_add(elapsed).filter(|v| *v <= i64::MAX as u64) else {
            self.health("invalid_timer_timing", 1);
            return;
        };
        self.metrics
            .record("ros2.timer.start_delay", labels.clone(), delay);
        self.metrics
            .record("ros2.timer.release_to_finish", labels.clone(), finish);
        attrs.push(typed_attr(
            "ros2.timer.start_delay_ns",
            Value::IntValue(delay as i64),
        ));
        attrs.push(typed_attr(
            "ros2.timer.release_to_finish_ns",
            Value::IntValue(finish as i64),
        ));
        if let Some(deadline) = timing.deadline_ns {
            if deadline == 0 || deadline > i64::MAX as u64 {
                self.health("invalid_timer_timing", 1);
                return;
            }
            let missed = finish > deadline;
            self.metrics
                .count("ros2.timer.deadline_checks", labels.clone(), 1);
            self.metrics.count(
                "ros2.timer.deadline_misses",
                labels.clone(),
                u64::from(missed),
            );
            attrs.push(typed_attr(
                "ros2.timer.deadline_ns",
                Value::IntValue(deadline as i64),
            ));
            attrs.push(typed_attr(
                "ros2.timer.deadline_missed",
                Value::BoolValue(missed),
            ));
        }
    }

    pub fn expire(&mut self, now: Instant) {
        if let Some(activity) = &mut self.activity {
            activity.expire(now);
        }
        self.metrics.expire(now);
        let expired = self.pairs.expire(now);
        self.health("service_expired", expired);
    }

    pub fn ingest(&mut self, event: Event) {
        match event {
            Event::ProfilePoll(poll) => {
                // Give Grafana a baseline before the first isolated decision.
                // Legacy runs and profiles without a log reader pay no cost.
                if poll.logs_enabled
                    && !self
                        .observation
                        .as_ref()
                        .is_some_and(observation::Observation::logs_enabled)
                {
                    self.metrics.reserve_health([
                        "profile_log_accepted",
                        "profile_log_filtered",
                        "profile_log_unclassified",
                    ]);
                }
                self.observation = Some(observation::Observation::receive(poll));
            }
            Event::Graph {
                nodes,
                publishers,
                subscriptions,
            } => {
                for (name, value) in [
                    ("ros2.graph.nodes", nodes),
                    ("ros2.graph.publishers", publishers),
                    ("ros2.graph.subscriptions", subscriptions),
                ] {
                    self.metrics.gauge(name, vec![], value);
                }
            }
            Event::Topic {
                topic,
                count,
                gap_ns,
                receipt_unix_ns,
                visible,
                matched,
                coverage,
            } => {
                let labels = vec![("ros2.topic", topic)];
                if receipt_unix_ns.is_some() || (count == 0 && self.observation.is_some()) {
                    self.metrics.topic_receipt(labels.clone(), receipt_unix_ns);
                }
                self.metrics
                    .count("ros2.topic.observed.messages", labels.clone(), count.into());
                if let Some(gap) = gap_ns {
                    self.metrics
                        .record("ros2.topic.observed.gap", labels.clone(), gap);
                }
                if let Some(n) = visible {
                    self.metrics
                        .gauge("ros2.topic.publishers.visible", labels.clone(), n);
                }
                if let Some(n) = matched {
                    self.metrics
                        .gauge("ros2.topic.publishers.matched", labels.clone(), n);
                }
                let code = match coverage.as_str() {
                    "full" => 1,
                    "partial" => 2,
                    "unavailable" => 3,
                    "disabled" => 4,
                    _ => 0,
                };
                self.metrics.gauge("ros2.topic.coverage", labels, code);
            }
            Event::Health { reason, count } => self.health(&reason, count),
            Event::Log {
                body,
                logger,
                severity,
                stamp_ns,
                observed_unix_ns,
                clock,
                file,
                function,
                line,
            } => {
                if self.logs.len() >= MAX_PENDING {
                    self.health("log_buffer_full", 1);
                    return;
                }
                let (number, name) = roskva_profile::profile::Severity::from_ros(severity)
                    .map_or((0, "UNKNOWN"), |level| level.otel());
                let mut attrs = vec![
                    attr("ros2.logger", logger),
                    attr("ros2.clock", &clock),
                    typed_attr("ros2.source_stamp_ns", Value::IntValue(stamp_ns)),
                ];
                if !file.is_empty() {
                    attrs.push(attr("code.file.path", file));
                }
                if !function.is_empty() {
                    attrs.push(attr("code.function.name", function));
                }
                if line != 0 {
                    attrs.push(typed_attr("code.line.number", Value::IntValue(line.into())));
                }
                self.logs.push(LogRecord {
                    time_unix_nano: if clock == "unix" {
                        stamp_ns.max(0) as u64
                    } else {
                        0
                    },
                    observed_time_unix_nano: observed_unix_ns
                        .filter(|n| *n != 0)
                        .unwrap_or_else(now_ns),
                    severity_number: number,
                    severity_text: name.into(),
                    attributes: attrs,
                    body: Some(AnyValue {
                        value: Some(Value::StringValue(body)),
                    }),
                    ..Default::default()
                });
            }
            Event::Service {
                service,
                gid,
                sequence,
                phase,
                stamp_ns,
                clock,
                epoch,
            } => {
                if clock != "unix" || stamp_ns <= 0 {
                    self.health("service_clock", 1);
                    return;
                }
                if service.len() > 256 || gid.len() > 128 || gid.is_empty() {
                    self.health("invalid_identity", 1);
                    return;
                }
                match self.pairs.push(
                    (service.clone(), gid, sequence),
                    phase,
                    Stamp {
                        epoch,
                        nanos: stamp_ns as u64,
                    },
                    Instant::now(),
                ) {
                    PairResult::Pending => (),
                    PairResult::Duplicate => self.health("service_duplicate", 1),
                    PairResult::Discard(reason) => self.health(reason, 1),
                    PairResult::Complete { start, duration } => {
                        self.metrics.record(
                            "ros2.service.round_trip.duration",
                            vec![("ros2.service", service.clone())],
                            duration,
                        );
                        self.span(
                            &service,
                            SpanKind::Client,
                            Some(start),
                            duration,
                            vec![attr("ros2.service", &service)],
                            false,
                        );
                    }
                }
            }
            Event::Callback {
                boundary,
                kind,
                runtime,
                entity,
                process,
                invocation,
                duration_ns,
                timer,
                start_unix_ns,
                outcome,
                delivery,
                entity_instance,
            } => {
                if let Some(activity) = &mut self.activity {
                    activity.record(&process, &runtime, &boundary, &kind);
                }
                let labels = vec![
                    ("ros2.boundary", boundary.name().into()),
                    ("ros2.kind", kind.label().into()),
                    ("ros2.runtime", runtime),
                ];
                let mut attrs = labels.iter().map(|(k, v)| attr(k, v)).collect::<Vec<_>>();
                if matches!(kind, Kind::Timer) {
                    if let Some(timing) = timer {
                        self.timer(&labels, &mut attrs, timing, duration_ns);
                    } else {
                        self.health("timer_schedule_unavailable", 1);
                    }
                } else if timer.is_some() {
                    self.health("invalid_timer_timing", 1);
                }
                self.metrics
                    .record("ros2.callback.duration", labels, duration_ns);
                if let Some(id) = entity_instance {
                    attrs.push(attr("ros2.entity.instance", id));
                }
                if let Some(path) = delivery {
                    attrs.push(attr("ros2.delivery", path));
                }
                attrs.extend([
                    attr("ros2.entity", entity),
                    attr("ros2.process.instance", process),
                    attr("ros2.invocation", invocation),
                    attr("ros2.outcome", &outcome),
                ]);
                self.span(
                    boundary.name(),
                    SpanKind::Internal,
                    start_unix_ns,
                    duration_ns,
                    attrs,
                    outcome == "error",
                );
            }
        }
    }

    fn span(
        &mut self,
        name: &str,
        kind: SpanKind,
        start: Option<u64>,
        duration: u64,
        attributes: Vec<KeyValue>,
        error: bool,
    ) {
        let Some((start, end)) = start
            .filter(|s| *s > 0)
            .and_then(|s| s.checked_add(duration).map(|e| (s, e)))
        else {
            self.health("unplaced_span", 1);
            return;
        };
        if self.sample_rate == 0.0 {
            self.health("sampled_out", 1);
            return;
        }
        let mut id = [0u8; 24];
        if getrandom::fill(&mut id).is_err()
            || id[..16].iter().all(|b| *b == 0)
            || id[16..].iter().all(|b| *b == 0)
        {
            self.health("id_failure", 1);
            return;
        }
        let draw = u64::from_le_bytes(id[..8].try_into().unwrap());
        if self.sample_rate < 1.0 && (draw as f64) / (u64::MAX as f64) >= self.sample_rate {
            self.health("sampled_out", 1);
            return;
        }
        if self.spans.len() >= MAX_PENDING {
            self.health("span_buffer_full", 1);
            return;
        }
        self.spans.push(Span {
            name: name.into(),
            kind: kind.into(),
            trace_id: id[..16].to_vec(),
            span_id: id[16..].to_vec(),
            flags: 1,
            start_time_unix_nano: start,
            end_time_unix_nano: end,
            attributes,
            status: error.then(|| Status {
                code: 2,
                ..Default::default()
            }),
            ..Default::default()
        });
    }
}
