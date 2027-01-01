// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use super::*;
use crate::profile::parse;

const TYPE: &str = "std_msgs/msg/Int32";
const ALL: &str = "version: 1\nnodes: {include: ['/**']}\ntopics: {include: ['/**']}";

fn graph(names: &[&str]) -> Graph {
    Graph {
        topics: names
            .iter()
            .map(|&name| (name.to_owned(), vec![TYPE.to_owned()]))
            .collect(),
        ..Graph::default()
    }
}

fn batch(count: usize) -> Graph {
    Graph {
        topics: (0..count)
            .map(|n| (format!("/t{n:02}"), vec![TYPE.to_owned()]))
            .collect(),
        ..Graph::default()
    }
}

#[test]
fn absent_wildcards_retire_only_after_two_good_polls_and_literals_stay() {
    let profile = parse(
        r#"
version: 1
namespaces: {include: [/robot1]}
topics: {include: [/robot1/scan, "/**"], exclude: ["/robot1/debug/**"]}
"#,
    )
    .unwrap();
    let mut live = Live::new(&profile).unwrap();
    let mut poll = |names: &[&str]| live.reconcile(&profile, graph(names));
    let waiting = poll(&[]).unwrap();
    assert_eq!(
        waiting.topics,
        BTreeMap::from([("/robot1/scan".to_string(), vec![])])
    );
    let seen = poll(&[
        "/robot10/odom",
        "/robot1/scan",
        "/robot1/odom",
        "/robot1/debug/a",
        "/robot1/_hidden",
    ])
    .unwrap();
    assert_eq!(seen.topics.len(), 2);
    assert_eq!(seen.topics["/robot1/scan"], [TYPE]);
    assert_eq!(seen.topics["/robot1/odom"], [TYPE]);
    assert!(poll(&["invalid"]).is_err());
    assert!(poll(&[]).unwrap().topics["/robot1/odom"].is_empty());
    assert_eq!(
        poll(&["/robot1/odom"]).unwrap().topics["/robot1/odom"],
        [TYPE]
    );
    assert_eq!(poll(&[]).unwrap().topics.len(), 2);
    assert_eq!(poll(&[]).unwrap().topics, waiting.topics);
    assert_eq!(poll(&["/robot1/odom"]).unwrap().topics.len(), 2);
}

#[test]
fn startup_rejects_excess_before_running_and_empty_start_is_valid() {
    let profile = parse(ALL).unwrap();
    let mut live = Live::new(&profile).unwrap();
    let mut crowded = Graph {
        nodes: (0..=selection::MAX_NODES)
            .map(|i| format!("/n{i}"))
            .collect(),
        ..Graph::default()
    };
    assert!(live.reconcile(&profile, crowded).is_err());
    assert!(live.reconcile(&profile, batch(MAX_TOPICS + 1)).is_err());
    assert!(
        live.reconcile(&profile, Graph::default())
            .unwrap()
            .topics
            .is_empty()
    );
    crowded = batch(MAX_TOPICS + 1);
    let admitted = live.reconcile(&profile, crowded).unwrap();
    assert_eq!(admitted.topics.len(), MAX_TOPICS);
    assert_eq!(admitted.deferred, 1);
    assert!(!admitted.topics.contains_key("/t16"));
}

#[test]
fn new_matches_cannot_displace_existing_readers_and_deferred_retry_in_order() {
    let profile = parse(ALL).unwrap();
    let mut live = Live::new(&profile).unwrap();
    let initial = live.reconcile(&profile, batch(MAX_TOPICS)).unwrap();
    let changed = || {
        let mut candidates = batch(MAX_TOPICS - 1);
        for name in ["/b", "/a"] {
            candidates.topics.insert(name.into(), vec![TYPE.into()]);
        }
        candidates
    };
    let first = live.reconcile(&profile, changed()).unwrap();
    assert!(initial.topics.keys().eq(first.topics.keys()));
    assert_eq!(first.deferred, 2);
    let second = live.reconcile(&profile, changed()).unwrap();
    assert_eq!(second.deferred, 1);
    assert!(second.topics.contains_key("/a"));
    assert!(!second.topics.contains_key("/b"));
    assert_eq!(second.topics.len(), MAX_TOPICS);
}

#[test]
fn retired_names_can_return_at_lifetime_limit_but_new_names_are_deferred() {
    let profile = parse(ALL).unwrap();
    let mut live = Live::new(&profile).unwrap();
    for n in 0..MAX_DISTINCT_TOPICS {
        let name = format!("/sensor{n}");
        let update = live.reconcile(&profile, graph(&[&name])).unwrap();
        assert_eq!(update.deferred, 0);
        assert!(update.topics.contains_key(&name));
    }
    let update = live
        .reconcile(&profile, graph(&["/sensor0", "/extra"]))
        .unwrap();
    assert_eq!(update.deferred, 1);
    assert!(update.topics.contains_key("/sensor0"));
    assert!(!update.topics.contains_key("/extra"));
    assert_eq!(live.slots.len(), MAX_DISTINCT_TOPICS);
}

#[test]
fn overlong_topic_names_never_reach_the_telemetry_label() {
    let profile = parse(ALL).unwrap();
    let mut live = Live::new(&profile).unwrap();
    let exact = format!("/{}", "a".repeat(MAX_TOPIC_BYTES - 1));
    let too_long = format!("{exact}b");
    assert!(selection::resolve(&profile, Some(graph(&[&too_long]))).is_err());
    assert!(live.reconcile(&profile, graph(&[&too_long])).is_err());
    assert_eq!(
        live.reconcile(&profile, graph(&[&exact]))
            .unwrap()
            .topics
            .len(),
        1
    );
    let now = live
        .reconcile(&profile, graph(&[&exact, &too_long]))
        .unwrap();
    assert_eq!(now.deferred, 1);
    assert!(!now.topics.contains_key(&too_long));
}

#[test]
fn incompatible_and_untrusted_discovery_cannot_retain_a_reader() {
    let profile = parse(ALL).unwrap();
    let mut live = Live::new(&profile).unwrap();
    let mut poll = |ty: &str| {
        let mut snapshot = graph(&["/safe", "/changing"]);
        snapshot
            .topics
            .get_mut("/changing")
            .unwrap()
            .push(ty.into());
        live.reconcile(&profile, snapshot).unwrap()
    };
    let conflict = poll("demo_msgs/msg/Array64");
    assert_eq!(
        conflict.topics["/changing"],
        ["demo_msgs/msg/Array64", TYPE]
    );
    for unsupported in [
        "",
        "../pkg/msg/Thing",
        "pkg.nested/msg/T",
        "pkg/srv/T",
        "pkg/msg/lower",
        "pkg/msg/T/more",
        "pkg/msg/T\n",
    ] {
        let blocked = poll(unsupported);
        assert_eq!(blocked.deferred, 1);
        assert_eq!(blocked.topics, graph(&["/safe"]).topics);
    }
    assert_eq!(poll(TYPE).topics["/changing"], [TYPE, TYPE]);
}

#[test]
fn blocked_literal_keeps_its_reservation_when_wildcards_compete() {
    let profile = parse("version: 1\ntopics: {include: [/required, '/**']}").unwrap();
    let mut live = Live::new(&profile).unwrap();
    let mut initial = graph(&["/required"]);
    initial
        .topics
        .insert("/required".into(), vec!["pkg/srv/Add".into()]);
    assert!(
        selection::resolve(&profile, Some(graph(&["/required"])))
            .unwrap()
            .warnings
            .iter()
            .all(|s| !s.contains("unsupported"))
    );
    assert!(
        selection::resolve(
            &profile,
            Some(Graph {
                topics: initial.topics.clone(),
                ..Graph::default()
            })
        )
        .unwrap()
        .warnings
        .iter()
        .any(|s| s.contains("unsupported"))
    );
    let first = live.reconcile(&profile, initial).unwrap();
    assert!(first.topics.is_empty());
    assert_eq!(first.deferred, 1);
    let mut saturated = batch(MAX_TOPICS);
    saturated
        .topics
        .insert("/required".into(), vec!["pkg/srv/Add".into()]);
    let unavailable = live.reconcile(&profile, saturated).unwrap();
    assert_eq!(unavailable.topics.len(), MAX_TOPICS - 1);
    assert_eq!(unavailable.deferred, 2);
    let mut restored = batch(MAX_TOPICS);
    restored
        .topics
        .insert("/required".into(), vec![TYPE.into()]);
    let recovered = live.reconcile(&profile, restored).unwrap();
    assert_eq!(recovered.deferred, 1);
    assert_eq!(recovered.topics["/required"], [TYPE]);
}

#[test]
fn live_presence_uses_selected_names_and_detects_recovery_under_constant_graph_totals() {
    use crate::profile::presence::PresenceState::*;
    let profile = parse(
        r#"version: 1
namespaces: {include: [/robot1]}
nodes:
  include: ["/robot1/nav/**", /robot1/nav/planner, /robot1/lidar]
  exclude: [/robot1/nav/secret]
"#,
    )
    .unwrap();
    let mut live = Live::new(&profile).unwrap();
    let mut poll = |driver: &str| {
        let graph = Graph {
            nodes: [driver, driver, "/robot10/nav/planner", "/robot1/nav/secret"]
                .map(String::from)
                .into(),
            ..Graph::default()
        };
        let update = live.reconcile(&profile, graph).unwrap();
        assert!(update.topics.is_empty());
        let snapshot = update.presence;
        assert_eq!(snapshot.nodes.len(), 2);
        assert_eq!(snapshot.nodes[0].name, "/robot1/lidar");
        assert_eq!(snapshot.nodes[0].state, Waiting);
        assert_eq!(snapshot.nodes[1].name, "/robot1/nav/planner");
        snapshot.nodes[1].clone()
    };
    let visible = poll("/robot1/nav/planner");
    assert_eq!(visible.state, Visible);
    assert_eq!(visible.instances, Some(2));
    let pending = poll("/robot1/other");
    assert_eq!(pending.state, Pending);
    assert_eq!(pending.last_seen_unix_ns, visible.last_seen_unix_ns);
    let missing = poll("/robot1/other");
    assert_eq!(missing.state, Missing);
    assert_eq!(missing.instances, Some(0));
    assert_eq!(missing.last_seen_unix_ns, visible.last_seen_unix_ns);
    assert_eq!(poll("/robot1/nav/planner").state, Visible);
    let lost = live.unavailable();
    assert!(
        lost.nodes
            .iter()
            .all(|n| n.instances.is_none() && n.state == Unknown)
    );
}

#[test]
fn node_label_budget_matches_preview_and_oversized_late_matches_are_deferred() {
    let profile = parse(ALL).unwrap();
    let mut live = Live::new(&profile).unwrap();
    live.set_interval(std::time::Duration::from_secs(1));
    let exact = format!("/{}", "a".repeat(selection::MAX_NODE_BYTES - 1));
    let too_long = format!("{exact}b");
    let snapshot = |nodes| Graph {
        nodes,
        ..Graph::default()
    };
    let overflow = || snapshot(vec![too_long.clone()]);
    assert!(selection::resolve(&profile, Some(overflow())).is_err());
    assert!(live.reconcile(&profile, overflow()).is_err());
    let exact_graph = || snapshot(vec![exact.clone()]);
    assert!(selection::resolve(&profile, Some(exact_graph())).is_ok());
    assert!(live.reconcile(&profile, exact_graph()).is_ok());
    let update = live
        .reconcile(&profile, snapshot(vec![too_long, exact.clone()]))
        .unwrap();
    assert_eq!(update.presence.nodes.len(), 1);
    assert_eq!(update.presence.nodes[0].name, exact);
    assert_eq!(update.presence.deferred_nodes, 1);
}
