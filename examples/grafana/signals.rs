// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use crate::{
    panels::*,
    queries::{self as q, AGENT, LOGS, SCOPE},
};
use roskva_profile::profile::Severity;
use serde_json::json;

pub fn topics(grid: &mut Grid) {
    let filter = q::topics();
    let coverage = q::current_gauge(&format!("ros2_topic_coverage{{{filter}}}"));
    let mut status = stat(
        12,
        "Topic coverage",
        "Most recent valid report per topic. Partial means some publishers were unmatched. No report is distinct from zero publishers.",
        target(&coverage, TOPIC, true),
        "short",
        "No recent coverage",
    );
    let mut receipt = stat(
        23,
        "Last receipt age",
        "Seconds since the last message received by this observer. Absent until first receipt. Quiet event-driven topics may be normal.",
        target(&q::receipt_age(), TOPIC, true),
        "s",
        "No recent report",
    );
    for card in [&mut status, &mut receipt] {
        card["options"]["orientation"] = json!("vertical");
        card["options"]["textMode"] = json!("value_and_name");
        card["options"]["text"] = json!({"titleSize":13});
    }
    grid.row(
        5,
        [
            (
                12,
                mapped(
                    status,
                    &[
                        (0, "Unknown", "gray"),
                        (1, "Full", "green"),
                        (2, "Partial", "orange"),
                        (3, "Unavailable", "red"),
                        (4, "Disabled", "gray"),
                    ],
                ),
            ),
            (12, receipt),
        ],
    );
    let publishers = gauge_history(
        6,
        "Matched and visible publishers",
        "Compare writer discovery with reader matching. A shared topic may include writers from other namespaces.",
        &filter,
        TOPIC,
        &[
            ("Visible", "ros2_topic_publishers_visible"),
            ("Matched", "ros2_topic_publishers_matched"),
        ],
    );
    let rate = history(
        2,
        "Received messages per second",
        "Observed deliveries, including shared writers. Rates need multiple samples.",
        &q::rate("ros2_topic_observed_messages", &filter),
        TOPIC,
        "ops",
    );
    let gap = history(
        24,
        "Receipt gap p95",
        "Observed inter-arrival time. No new gaps are measured while traffic is silent. Check last receipt age too.",
        &q::p95("ros2_topic_observed_gap", &filter, "ros2_topic"),
        TOPIC,
        "s",
    );
    grid.row(7, [(8, publishers), (8, rate), (8, gap)]);
}

// timestamp() drops the metric name. Evaluate each gauge independently so
// matched/visible values with otherwise identical labels can coexist.
fn gauge_history(
    id: u32,
    title: &str,
    description: &str,
    selectors: &str,
    legend: &str,
    gauges: &[(&str, &str)],
) -> serde_json::Value {
    let mut targets = vec![];
    for (reference, (label, metric)) in ('A'..='Z').zip(gauges) {
        let expr = q::current_gauge(&format!("{metric}{{{selectors}}}"));
        let mut data = target(&expr, &format!("{label} · {legend}"), false);
        data["refId"] = json!(reference);
        targets.push(data);
    }
    panel(id, title, "timeseries", description, json!(targets))
}

pub fn logs(grid: &mut Grid) {
    let floor = stat(
        25,
        "Forwarding severity floor",
        "Effective ROS severity floor for this observer. Lowering the display severity cannot recover discarded messages.",
        target(&q::policy(), OBSERVER, true),
        "short",
        "No recent profile",
    );
    let mut levels = vec![
        (-1, "Observer data stale", "purple"),
        (0, "Logs disabled", "gray"),
    ];
    for level in [
        Severity::Debug,
        Severity::Info,
        Severity::Warn,
        Severity::Error,
        Severity::Fatal,
    ] {
        levels.push((level as i64, level.otel().1, "blue"));
    }
    let mut decisions = stat(
        26,
        "Log decisions in range",
        "Estimated increases per agent. Unclassified is a subset of filtered. Increases need a baseline. Display filters do not change these counts.",
        target(
            &q::decisions(),
            "{{reason}} · {{ros2_scope}} · {{instance}}",
            true,
        ),
        "short",
        "No counter baseline",
    );
    decisions["options"]["orientation"] = json!("vertical");
    decisions["options"]["textMode"] = json!("value_and_name");
    decisions["options"]["text"] = json!({"titleSize":13});
    decisions["fieldConfig"]["defaults"]["decimals"] = json!(0);
    decisions["transformations"] =
        json!([{"id":"renameByRegex","options":{"regex":"^profile_log_","renamePattern":""}}]);
    let loki = json!({"type":"loki","uid":"loki"});
    let count = format!("sum(count_over_time({LOGS} | keep ros2_scope [$__range])) or vector(0)");
    let mut matched = stat(
        28,
        "Matching logs in range",
        "Forwarded records across the displayed scopes, logger names and levels. Check policy and freshness separately.",
        json!({"refId":"A","expr":count,"queryType":"instant"}),
        "short",
        "No result",
    );
    matched["datasource"] = loki.clone();
    grid.row(
        5,
        [
            (6, mapped(floor, &levels)),
            (10, decisions),
            (
                8,
                mapped(matched, &[(0, "No matching logs received", "gray")]),
            ),
        ],
    );
    let lines = format!(
        r#"{LOGS} | line_format "{{{{.severity_text}}}}  {{{{.ros2_logger}}}}  {{{{ __line__ }}}}""#
    );
    let mut logs = panel(
        7,
        "ROS logs",
        "logs",
        "Forwarded records only. Logger names are independent of node identity. Expand a line for metadata. Use the same time window as the presence timeline.",
        json!([{"refId":"A","expr":lines,"queryType":"range"}]),
    );
    logs["datasource"] = loki;
    logs["options"] = json!({"showTime":true,"wrapLogMessage":true,"sortOrder":"Descending","enableLogDetails":true});
    grid.row(8, [(24, logs)]);
}

pub fn domain_totals(grid: &mut Grid) {
    let total = |id, title, metric| {
        let expr = q::current_gauge(&q::scoped(metric));
        (
            8,
            stat(
                id,
                title,
                "All visible participants in this observer's domain, excluding the observer. Independent of the node and namespace controls.",
                target(&expr, OBSERVER, true),
                "short",
                "No recent report",
            ),
        )
    };
    grid.row(
        3,
        [
            total(15, "Domain · visible nodes", "ros2_graph_nodes"),
            total(16, "Domain · visible publishers", "ros2_graph_publishers"),
            total(
                17,
                "Domain · visible subscriptions",
                "ros2_graph_subscriptions",
            ),
        ],
    );
}

pub fn domain(grid: &mut Grid) {
    let events = q::rate("ros2_collection_events", SCOPE);
    grid.row(
        7,
        [
            (
                12,
                gauge_history(
                    1,
                    "Visible ROS graph",
                    "Domain totals over time, independent of selected names.",
                    SCOPE,
                    OBSERVER,
                    &[
                        ("Nodes", "ros2_graph_nodes"),
                        ("Publishers", "ros2_graph_publishers"),
                        ("Subscriptions", "ros2_graph_subscriptions"),
                    ],
                ),
            ),
            (
                12,
                history(
                    5,
                    "Collection events per second",
                    "Scope-wide diagnostics, including loss and filtering.",
                    &format!("sum by ({AGENT}, reason) ({events})"),
                    &format!("{OBSERVER} · {{{{reason}}}}"),
                    "ops",
                ),
            ),
        ],
    );
}

pub fn instrumented(grid: &mut Grid) {
    let boundary = format!("{OBSERVER} · {{{{ros2_boundary}}}}");
    let checks = q::scoped("ros2_timer_deadline_checks");
    let misses = q::scoped("ros2_timer_deadline_misses");
    grid.row(5,[
        (12,stat(13,"Timer checks since agent start","Last cumulative count of completions with an explicit budget.",
            target(&checks,&boundary,false),"short","No samples")),
        (12,warn_positive(stat(14,"Late completions since agent start","Last cumulative misses divided by checked completions per agent. Skipped releases are unmeasured.",
            target(&format!("{misses} / ({checks} > 0)"),&boundary,false),"percentunit","No samples"),"orange"))
    ]);
    let percentile = |id, title, metric, labels, legend: &str| {
        history(
            id,
            title,
            "Instrumented measurements only. Selecting a node does not turn on tracing.",
            &q::p95(metric, SCOPE, labels),
            legend,
            "s",
        )
    };
    grid.row(
        7,
        [
            (
                12,
                percentile(
                    3,
                    "Callback duration p95",
                    "ros2_callback_duration",
                    "ros2_kind, ros2_boundary",
                    &format!("{boundary} · {{{{ros2_kind}}}}"),
                ),
            ),
            (
                12,
                percentile(
                    4,
                    "Client round-trip duration p95",
                    "ros2_service_round_trip_duration",
                    "ros2_service",
                    &format!("{OBSERVER} · {{{{ros2_service}}}}"),
                ),
            ),
        ],
    );
    grid.row(
        7,
        [
            (
                8,
                percentile(
                    9,
                    "Timer start delay p95",
                    "ros2_timer_start_delay",
                    "ros2_boundary",
                    &boundary,
                ),
            ),
            (
                8,
                percentile(
                    10,
                    "Release to finish p95",
                    "ros2_timer_release_to_finish",
                    "ros2_boundary",
                    &boundary,
                ),
            ),
            (
                8,
                history(
                    11,
                    "Timer deadline misses / s",
                    "Rate of late checked completions.",
                    &q::rate("ros2_timer_deadline_misses", SCOPE),
                    &boundary,
                    "ops",
                ),
            ),
        ],
    );
    let mut traces = panel(
        8,
        "Measured spans",
        "table",
        "Sampled traces from instrumented workloads.",
        json!([{"refId":"A","queryType":"traceql","query":r#"{resource.service.name = "roskva-agent" && resource.ros2.scope =~ `${scope:regex}`}"#,
            "tableType":"traces","limit":50}]),
    );
    traces["datasource"] = json!({"type":"tempo","uid":"tempo"});
    grid.row(8, [(24, traces)]);
}
