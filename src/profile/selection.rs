// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Resolve one validated profile against a discovery snapshot, without ROS or I/O.
use super::{Profile, Rules, valid_name};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const MAX_NODES: usize = 64;
pub(super) const MAX_TOPICS: usize = 16;
// Metric labels in the receiving agent are bounded to 256 bytes.
pub const MAX_NODE_BYTES: usize = 256;
pub(super) const MAX_TOPIC_BYTES: usize = MAX_NODE_BYTES;
pub const MAX_DISCOVERED: usize = 4096;

#[derive(Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Graph {
    pub(super) nodes: Vec<String>,
    /// A topic with subscribers alone has no writer types.
    pub(super) topics: BTreeMap<String, Vec<String>>,
}

#[derive(Debug, Serialize)]
pub(super) struct Plan {
    /// Zero instances or an empty type list means waiting.
    pub(super) nodes: BTreeMap<String, usize>,
    pub(super) topics: BTreeMap<String, Vec<String>>,
    pub(super) warnings: Vec<String>,
}

impl Plan {
    pub(super) fn check_limits(&self) -> Result<(), String> {
        fn check<T>(
            kind: &str,
            names: &BTreeMap<String, T>,
            limit: usize,
            max_bytes: usize,
        ) -> Result<(), String> {
            let count = names.len();
            if count > limit {
                return Err(format!(
                    "{kind}s: {count} selected names exceed limit {limit} including waiting names. Narrow {kind}s.include"
                ));
            }
            if names.keys().any(|name| name.len() > max_bytes) {
                return Err(format!(
                    "selected {kind} exceeds {max_bytes} bytes. Narrow {kind}s.include"
                ));
            }
            Ok(())
        }
        check("node", &self.nodes, MAX_NODES, MAX_NODE_BYTES)?;
        check("topic", &self.topics, MAX_TOPICS, MAX_TOPIC_BYTES)
    }
}

/// Discovery strings are untrusted inputs to the adapter's message type loader.
/// An empty list means no publisher is currently visible and requires no import.
pub(super) fn supported_types(types: &[String]) -> bool {
    types.iter().all(|ty| {
        let Some((package, message)) = ty.split_once("/msg/") else {
            return false;
        };
        package
            .as_bytes()
            .first()
            .is_some_and(u8::is_ascii_lowercase)
            && package
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
            && message
                .as_bytes()
                .first()
                .is_some_and(u8::is_ascii_uppercase)
            && message
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_')
    })
}

/// Match whole segments. Only the most recent ** needs a retry point:
/// once a later ** is reached it can absorb any further skipped segments.
pub(super) fn matches(pattern: &str, name: &str, separator: char) -> bool {
    let mut tokens = pattern.split(separator);
    let mut segments = name.split(separator).peekable();
    let mut retry = None;
    while let Some(&segment) = segments.peek() {
        match tokens.next() {
            Some("**") => retry = Some((tokens.clone(), segments.clone())),
            Some(token) if token == "*" || token == segment => {
                segments.next();
            }
            _ => {
                let Some((suffix, skipped)) = &mut retry else {
                    return false;
                };
                skipped.next();
                tokens = suffix.clone();
                segments = skipped.clone();
            }
        }
    }
    tokens.all(|token| token == "**")
}

fn logger_warnings(profile: &Profile) -> Vec<String> {
    let mut warnings = vec![];
    if profile.logs.enabled {
        let rules = &profile.logs.loggers;
        for name in &rules.include {
            if !name.contains('*') && rules.exclude.iter().any(|rule| matches(rule, name, '.')) {
                warnings.push(format!("logs.loggers: {name} blocked by exclusion"));
            }
        }
    }
    warnings
}

fn in_namespace(rules: &Rules, name: &str) -> bool {
    // Require a descendant of the namespace, never the namespace's own name.
    let contains = |root: &String| {
        root == "/"
            || name
                .strip_prefix(root)
                .is_some_and(|tail| tail.starts_with('/'))
    };
    rules.include.iter().any(contains) && !rules.exclude.iter().any(contains)
}

fn requires_literal(topic: &str) -> bool {
    matches!(topic, "/parameter_events" | "/rosout")
        || topic.split('/').any(|part| part.starts_with('_'))
}

#[derive(Clone, Copy, PartialEq)]
enum Signal {
    Node,
    Topic,
}

/// Keep literal requests pending even when discovery has no matching entry.
/// Wildcards only ever expand against actual names in a completed snapshot.
fn select<T: Default>(
    profile: &Profile,
    signal: Signal,
    inventory: Option<BTreeMap<String, T>>,
    warnings: &mut Vec<String>,
) -> Result<BTreeMap<String, T>, String> {
    let (field, rules) = match signal {
        Signal::Node => ("nodes", &profile.nodes),
        Signal::Topic => ("topics", &profile.topics),
    };
    let allowed = |name: &str| {
        in_namespace(&profile.namespaces, name)
            && !rules
                .exclude
                .iter()
                .any(|pattern| matches(pattern, name, '/'))
    };
    let mut selected = BTreeMap::new();
    let mut wildcards = BTreeMap::new();
    for pattern in &rules.include {
        if pattern.contains('*') {
            wildcards.insert(pattern, false);
        } else if allowed(pattern) {
            selected.insert(pattern.clone(), T::default());
        } else {
            warnings.push(format!(
                "{field}: {pattern} blocked by namespace or exclusion"
            ));
        }
    }
    if signal == Signal::Topic && !wildcards.is_empty() {
        warnings.push("topics: wildcard subscriptions may add traffic as publishers appear".into());
    }
    if let Some(entries) = inventory {
        let mut blocked = 0;
        for (name, value) in entries {
            if name.len() > 1024 || !valid_name(&name) {
                return Err(format!("invalid ROS name in discovered {field}"));
            }
            let mut matched = false;
            let eligible = allowed(&name) && (signal == Signal::Node || !requires_literal(&name));
            for (pattern, hit) in &mut wildcards {
                if matches(pattern, &name, '/') {
                    matched = true;
                    *hit |= eligible;
                }
            }
            if (matched && eligible) || selected.contains_key(&name) {
                selected.insert(name, value);
            } else if matched {
                blocked += 1;
            }
        }
        if blocked > 0 {
            warnings.push(format!(
                "{field}: {blocked} wildcard matches blocked by namespace, exclusion or special-topic policy"
            ));
        }
        for (pattern, hit) in wildcards {
            if !hit {
                warnings.push(format!("{field}: {pattern} has no eligible matches"));
            }
        }
    }
    Ok(selected)
}

/// Without a graph only literals consume the budget. Unlike an empty graph,
/// offline validation cannot conclude that a wildcard has no matches.
pub(super) fn resolve(profile: &Profile, graph: Option<Graph>) -> Result<Plan, String> {
    let mut plan = candidates(profile, graph)?;
    plan.check_limits()?;
    for (name, types) in &plan.topics {
        if types
            .iter()
            .any(|t| t.is_empty() || !t.bytes().all(|b| b.is_ascii_graphic()))
        {
            return Err(format!("invalid discovered publisher type for {name}"));
        }
        if !supported_types(types) {
            plan.warnings.push(format!(
                "topics: unsupported publisher type for {name}, live reader deferred"
            ));
        }
        if types.first() != types.last() {
            plan.warnings
                .push(format!("topics: conflicting publisher types for {name}"));
        }
    }
    Ok(plan)
}

/// Expansion precedes admission. Both preview and startup require the entire
/// selection to fit. Later live polls can defer new names to preserve readers.
pub(super) fn candidates(profile: &Profile, graph: Option<Graph>) -> Result<Plan, String> {
    let (instances, publishers) = if let Some(graph) = graph {
        if graph.nodes.len() > MAX_DISCOVERED || graph.topics.len() > MAX_DISCOVERED {
            return Err(format!(
                "graph exceeds preview limit of {MAX_DISCOVERED} node instances or topic names"
            ));
        }
        let mut counts = BTreeMap::<_, usize>::new();
        for name in graph.nodes {
            *counts.entry(name).or_default() += 1;
        }
        (Some(counts), Some(graph.topics))
    } else {
        (None, None)
    };
    let mut warnings = logger_warnings(profile);
    let nodes = select(profile, Signal::Node, instances, &mut warnings)?;
    let mut topics = select(profile, Signal::Topic, publishers, &mut warnings)?;
    for types in topics.values_mut() {
        types.sort_unstable();
    }
    Ok(Plan {
        nodes,
        topics,
        warnings,
    })
}

#[cfg(test)]
mod tests;
