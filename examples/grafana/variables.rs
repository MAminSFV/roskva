// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Keep selector dependencies acyclic. The logger is entered as a literal
//! because it is structured metadata and cannot be listed as a stream label.
use crate::{
    panels::mimir,
    queries::{SCOPE, subtree},
};
use serde_json::{Value, json};

fn variable(name: &str, label: &str, all: &str) -> Value {
    json!({
        "name":name, "label":label, "multi":true, "includeAll":true, "allValue":all,
        "current":{"text":"All","value":"$__all"}, "allowCustomValue":false
    })
}

fn query(name: &str, label: &str, all: &str, definition: &str) -> Value {
    let mut var = variable(name, label, all);
    var["type"] = json!("query");
    var["allowCustomValue"] = json!(true);
    var["datasource"] = mimir();
    var["query"] = json!({"query":definition, "refId":format!("{name}-values")});
    var["definition"] = json!(definition);
    // Load suggestions once and on parent changes. Grafana 12.1 resets a
    // bookmarked value absent from refreshed options to All on each time tick.
    var["refresh"] = json!(1);
    var["sort"] = json!(1);
    var
}

fn namespaces() -> Value {
    // Offer top-level and immediate parent paths for both kinds of stored
    // names. Custom values let the operator choose any intermediate parent.
    let mut paths = vec![];
    for (metric, label) in [
        ("ros2_node_presence", "ros2_node"),
        ("ros2_topic_coverage", "ros2_topic"),
    ] {
        let data = format!(r#"last_over_time({metric}{{{SCOPE},{label}=~"/.+/.+"}}[$__range])"#);
        for pattern in [r"(/[^/]+)/.+", r"(.+)/[^/]+"] {
            paths.push(format!(
                r#"label_replace({data},"ns","$1","{label}","{pattern}")"#
            ));
        }
    }
    let expr = format!("query_result(count by (ns) ({}))", paths.join(" or "));
    let mut var = query("namespace", "Namespace", ".*", &expr);
    var["regex"] = json!(r#"/ns="([^"]+)"/"#);
    var["description"] = json!(
        "Subtree root, e.g. /robot1/nav. All includes the root. Filters nodes and topics only."
    );
    var
}

fn names(name: &str, title: &str, metric: &str) -> Value {
    let label = format!("ros2_{name}");
    let selector = subtree(&label);
    query(
        name,
        title,
        ".+",
        &format!("label_values({metric}{{{selector}}}, {label})"),
    )
}

pub fn controls() -> Value {
    let mut logger = variable("logger", "Logger", ".*");
    logger["type"] = json!("custom");
    logger["query"] = json!("");
    logger["allowCustomValue"] = json!(true);
    logger["description"] =
        json!("Enter an exact forwarded logger name and press Enter. All includes every logger.");
    let mut severity = variable("severity", "Severity", ".*");
    severity["type"] = json!("custom");
    severity["query"] = json!("DEBUG,INFO,WARN,ERROR,FATAL,UNKNOWN");
    severity["description"] = json!(
        "Exact levels. Select WARN, ERROR and FATAL for warnings and above. Only forwarded logs are searchable."
    );
    json!({"list":[
        query("scope", "Observation scope", ".+", "label_values(ros2_scope)"),
        namespaces(),
        names("node","Node","ros2_node_presence"),
        names("topic","Topic","ros2_topic_coverage"),
        logger, severity
    ]})
}
