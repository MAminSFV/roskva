// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Expressions are shared by the instant view and range history. Interpolation
//! of multi-value selectors belongs to the datasource, never the user.
use roskva_profile::{
    GAUGE_TTL_SECONDS,
    profile::{PresenceState, STALE_CODE, STALE_INTERVALS},
};

pub const SCOPE: &str = r#"ros2_scope=~"${scope}""#;
pub const AGENT: &str = "ros2_scope, instance, robot_id";
pub const LOGS: &str = r#"{service_name="roskva-agent",ros2_scope=~"${scope}"} | ros2_logger=~"${logger}" | severity_text=~"${severity}""#;

pub fn scoped(metric: &str) -> String {
    format!("{metric}{{{SCOPE}}}")
}

pub fn subtree(label: &str) -> String {
    format!(r#"{SCOPE},{label}=~"${{namespace}}/.+""#)
}

pub fn topics() -> String {
    format!(r#"{},ros2_topic=~"${{topic}}""#, subtree("ros2_topic"))
}

fn node(metric: &str) -> String {
    format!(
        r#"ros2_node_{metric}{{{},ros2_node=~"${{node}}"}}"#,
        subtree("ros2_node")
    )
}

fn poll() -> String {
    scoped("ros2_observer_last_poll")
}

pub fn age() -> String {
    format!("clamp_min(time() - {}, 0)", poll())
}

// The last flag alone cannot detect the agent and observer stopping together.
// Backend sample times are truncated to milliseconds, hence the small tolerance.
fn fresh() -> String {
    let last = poll();
    let interval = scoped("ros2_observer_poll_interval");
    let flag = scoped("ros2_observer_fresh");
    format!(
        "(({flag} == bool 1) * (time() - {last} >= bool -0.001) * (time() - {last} < bool {STALE_INTERVALS} * {interval}))"
    )
}

pub fn health() -> String {
    format!(
        "({} * (1 + {}))",
        fresh(),
        scoped("ros2_observer_graph_available")
    )
}

pub fn deferred() -> String {
    format!(
        "{} and ({} == 2)",
        scoped("ros2_observer_deferred_nodes"),
        health()
    )
}

// Retired wildcards and absent optional fields must disappear immediately,
// even when the storage engine still returns the previous sample. Only
// presence can also have a later timestamp (the agent's stale transition).
fn current_node(metric: &str) -> String {
    current_node_at(metric, "")
}

fn current_node_at(metric: &str, at: &str) -> String {
    let comparison = if metric == "presence" { ">=" } else { "==" };
    let series = format!("{}{at}", node(metric));
    let last = format!("{}{at}", poll());
    format!(
        "({series} and (timestamp({series}) {comparison} on ({AGENT}) group_left() timestamp({last})))"
    )
}

pub fn presence() -> String {
    let rows = current_node("presence");
    let fresh = fresh();
    let graph = scoped("ros2_observer_graph_available");
    format!(
        "({rows} * on ({AGENT}) group_left() ({fresh} * {graph})) + on ({AGENT}) group_left() ({STALE_CODE} * (1 - {fresh}))"
    )
}

// Grafana 12 needs a time field even for an empty state timeline. Give the
// selection its own explicit empty band only when the entire range is empty.
pub fn no_history() -> String {
    // A zoom can fall entirely between polls. The presence query still
    // carries the latest valid row into the range via Prometheus lookback.
    // Check membership at the left edge so retired rows do not mask a gap.
    let initial = current_node_at("presence", " @ start()");
    format!(
        "-absent_over_time({}[$__range] @ end()) unless on () {initial}",
        node("presence")
    )
}

pub fn instances() -> String {
    format!(
        "({} * 1) and on ({AGENT}) ({} == 2)",
        current_node("instances"),
        health()
    )
}

pub fn seen_ms() -> String {
    format!("{} * 1000", current_node("last_seen"))
}

pub fn missing() -> String {
    format!(
        "sum by ({AGENT}) ({} == bool {}) and on ({AGENT}) ({} == 2)",
        current_node("presence"),
        PresenceState::Missing as i64,
        health()
    )
}

// Native, unprofiled runs also have domain and topic gauges. Respect their
// own expiry and suppress current values on known discovery or polling gaps.
pub fn current_gauge(series: &str) -> String {
    format!(
        "({series} and (time() - timestamp({series}) < {GAUGE_TTL_SECONDS})) unless on ({AGENT}) ({} < 2)",
        health()
    )
}

pub fn receipt_age() -> String {
    let receipt = current_gauge(&format!("ros2_topic_last_receipt{{{}}}", topics()));
    format!("clamp_min(time() - ({receipt}), 0)")
}

pub fn policy() -> String {
    let floor = scoped("ros2_observer_log_min_severity");
    let enabled = scoped("ros2_observer_logs_enabled");
    format!("({floor} * {enabled} + 1) * {} - 1", fresh())
}

pub fn decisions() -> String {
    format!(
        r#"sum by ({AGENT}, reason) (increase(ros2_collection_events{{{SCOPE},reason=~"profile_log_accepted|profile_log_filtered|profile_log_unclassified"}}[$__range]))"#
    )
}

pub fn rate(metric: &str, selectors: &str) -> String {
    format!("rate({metric}{{{selectors}}}[$__rate_interval])")
}

pub fn p95(metric: &str, selectors: &str, labels: &str) -> String {
    let rate = rate(&format!("{metric}_bucket"), selectors);
    format!("histogram_quantile(0.95, sum by (le, {AGENT}, {labels}) ({rate}))")
}
