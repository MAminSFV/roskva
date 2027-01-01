// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use super::*;
use crate::profile::parse;

#[test]
fn segment_globs_match_a_small_exhaustive_reference() {
    // The recursive definition is an independent oracle for tiny inputs only.
    fn accepts(tokens: &[&str], parts: &[&str]) -> bool {
        match tokens {
            [] => parts.is_empty(),
            ["**", rest @ ..] => (0..=parts.len()).any(|n| accepts(rest, &parts[n..])),
            [token, rest @ ..] => parts.split_first().is_some_and(|(part, tail)| {
                (*token == "*" || part == token) && accepts(rest, tail)
            }),
        }
    }
    fn words(alphabet: &[&'static str]) -> Vec<Vec<&'static str>> {
        let mut all = vec![vec![]];
        let mut start = 0;
        for _ in 0..4 {
            let end = all.len();
            for i in start..end {
                for &letter in alphabet {
                    let mut word = all[i].clone();
                    word.push(letter);
                    all.push(word);
                }
            }
            start = end;
        }
        all
    }
    let names = words(&["a", "A"]);
    for tokens in words(&["*", "**", "a", "A"]).iter().skip(1) {
        for parts in names.iter().skip(1) {
            let pattern = format!("/{}", tokens.join("/"));
            let name = format!("/{}", parts.join("/"));
            assert_eq!(
                matches(&pattern, &name, '/'),
                accepts(tokens, parts),
                "{pattern} {name}"
            );
        }
    }
}

#[test]
fn namespace_boundaries_exclusions_repeated_instances_and_waiting_names() {
    let profile = parse(
        r#"
version: 1
namespaces: {include: [/r1], exclude: [/r1/debug]}
nodes: {include: ["/**", /r1/driver, /r1/offline, /r10/outside], exclude: ["/**/skip"]}
topics: {include: [/r1/waiting]}
"#,
    )
    .unwrap();
    let graph = Graph {
        nodes: [
            "/r1",
            "/r1/driver",
            "/r1/driver",
            "/r1/debug/tool",
            "/r1/nav/skip",
            "/r10/driver",
        ]
        .map(String::from)
        .into(),
        topics: BTreeMap::from([("/r1/driver".into(), vec!["pkg/msg/T".into()])]),
    };
    let plan = resolve(&profile, Some(graph)).unwrap();
    assert_eq!(
        plan.nodes,
        BTreeMap::from([("/r1/driver".into(), 2), ("/r1/offline".into(), 0)])
    );
    assert_eq!(
        plan.topics,
        BTreeMap::from([("/r1/waiting".into(), vec![])])
    );
    assert!(plan.warnings.iter().any(|w| w.contains("/r10/outside")));
    assert!(plan.warnings.iter().all(|w| !w.contains("/r10/driver")));
}

#[test]
fn topic_policy_counts_publishers_and_requires_explicit_hidden_selection() {
    let profile = parse(
        r#"
version: 1
topics:
  include: ["/**", "/r/**", "/nothing/*", /parameter_events, /r/_explicit]
  exclude: ["/r/debug/**"]
"#,
    )
    .unwrap();
    let mut graph = Graph::default();
    for name in [
        "/rosout",
        "/r/_service_event",
        "/r/debug/foo",
        "/_hidden/data",
        "/r/_hidden",
        "/r/_explicit",
        "/parameter_events",
        "/r/no_writer",
    ] {
        graph.topics.insert(name.into(), vec![]);
    }
    graph
        .topics
        .insert("/r/scan".into(), ["B", "A", "A"].map(String::from).into());
    let plan = resolve(&profile, Some(graph)).unwrap();
    assert_eq!(
        plan.topics.keys().collect::<Vec<_>>(),
        [
            "/parameter_events",
            "/r/_explicit",
            "/r/no_writer",
            "/r/scan"
        ]
    );
    assert_eq!(plan.topics["/r/scan"], ["A", "A", "B"]);
    assert!(plan.warnings.iter().any(|w| w.contains("/nothing/*")));
    assert!(plan.warnings.iter().any(|w| w.contains("conflicting")));
    assert!(
        plan.warnings
            .iter()
            .any(|w| w.contains("5 wildcard matches blocked"))
    );
}

#[test]
fn offline_validation_counts_only_effective_literal_selections() {
    let mut profile = parse("version: 1").unwrap();
    profile.topics.include = (0..=MAX_TOPICS).map(|i| format!("/t{i}")).collect();
    assert!(resolve(&profile, None).is_err());
    profile.topics.exclude.push("/t0".into());
    assert!(
        resolve(&profile, None)
            .unwrap()
            .warnings
            .iter()
            .any(|w| w.contains("/t0"))
    );
}

#[test]
fn omitted_and_empty_name_allowlists_never_expand() {
    for yaml in [
        "version: 1",
        "version: 1\nnodes: {include: []}\ntopics: {include: []}",
        "version: 1\nnamespaces: {include: []}\nnodes: {include: [\"/**\"]}\ntopics: {include: [/scan]}",
    ] {
        let profile = parse(yaml).unwrap();
        let graph = Graph {
            nodes: vec!["/lidar".into()],
            topics: BTreeMap::from([("/scan".into(), vec!["pkg/msg/T".into()])]),
        };
        let plan = resolve(&profile, Some(graph)).unwrap();
        assert!(plan.nodes.is_empty() && plan.topics.is_empty(), "{yaml}");
    }
}

#[test]
fn caps_include_waiting_names_and_never_silently_truncate() {
    let profile = parse(
        r#"
version: 1
topics: {include: ["/**", /waiting]}
nodes: {include: ["/**"]}
"#,
    )
    .unwrap();
    let exact = || Graph {
        nodes: (0..MAX_NODES).map(|i| format!("/n{i}")).collect(),
        topics: (1..MAX_TOPICS)
            .map(|i| (format!("/t{i}"), vec![]))
            .collect(),
    };
    let plan = resolve(&profile, Some(exact())).unwrap();
    assert_eq!(plan.nodes.len(), MAX_NODES);
    assert_eq!(plan.topics.len(), MAX_TOPICS);
    let mut graph = exact();
    graph.nodes.push("/excess".into());
    assert!(
        resolve(&profile, Some(graph))
            .unwrap_err()
            .contains("nodes")
    );
    let mut graph = exact();
    graph.topics.insert("/excess".into(), vec![]);
    assert!(
        resolve(&profile, Some(graph))
            .unwrap_err()
            .contains("topics")
    );
}

#[test]
fn exclusions_apply_to_literal_loggers_without_assuming_node_ownership() {
    let profile = parse(
        r#"
version: 1
namespaces: {include: []}
logs:
  enabled: true
  min_severity: INFO
  loggers:
    include: [nav.driver, nav.sub.driver, nav2.driver]
    exclude: ["nav.**.driver"]
"#,
    )
    .unwrap();
    let warnings = resolve(&profile, None).unwrap().warnings;
    assert_eq!(warnings.len(), 2);
    assert!(warnings[0].contains("nav.driver"));
    assert!(warnings[1].contains("nav.sub.driver"));
    assert_eq!(
        resolve(&profile, Some(Graph::default())).unwrap().warnings,
        warnings
    );
}

#[test]
fn many_overlapping_stars_and_a_missing_suffix_finish_without_recursion() {
    let pattern = format!("{}/**/end", "/**/a".repeat(15));
    let prefix = "/a".repeat(510);
    assert!(matches(&pattern, &format!("{prefix}/end"), '/'));
    assert!(!matches(&pattern, &format!("{prefix}/End"), '/'));
}

#[test]
fn graph_limits_apply_before_filtering_and_count_duplicate_instances() {
    let profile = parse("version: 1").unwrap();
    let exact = || Graph {
        nodes: vec!["/driver".into(); MAX_DISCOVERED],
        topics: (0..MAX_DISCOVERED)
            .map(|i| (format!("/t{i}"), vec![]))
            .collect(),
    };
    assert!(resolve(&profile, Some(exact())).is_ok());
    let mut graph = exact();
    graph.nodes.push("/driver".into());
    assert!(resolve(&profile, Some(graph)).is_err());
    let mut graph = exact();
    graph.topics.insert("/extra".into(), vec![]);
    assert!(resolve(&profile, Some(graph)).is_err());
}

#[test]
fn discovery_rejects_oversize_and_malformed_input() {
    let profile = parse("version: 1\ntopics: {include: [/scan]}").unwrap();
    let with_name = |name| Graph {
        nodes: vec![name],
        ..Graph::default()
    };
    assert!(resolve(&profile, Some(with_name(format!("/{}", "a".repeat(1023))))).is_ok());
    assert!(resolve(&profile, Some(with_name(format!("/{}", "a".repeat(1024))))).is_err());
    assert!(resolve(&profile, Some(with_name("relative".into()))).is_err());
    let mut graph = Graph::default();
    graph
        .topics
        .insert("/scan".into(), vec!["bad\ntype".into()]);
    assert!(resolve(&profile, Some(graph)).is_err());
}
