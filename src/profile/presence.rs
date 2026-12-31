// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Presence is evidence about a fully qualified name, never a process identity.
use super::selection::{MAX_NODE_BYTES, MAX_NODES};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const WILDCARD_GRACE: Duration = Duration::from_secs(300);
pub const STALE_INTERVALS: u32 = 3;
/// Staleness overrides any poll state. It is never a valid input state.
pub const STALE_CODE: i64 = 5;

#[derive(Debug, Copy, Clone, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
#[repr(i64)]
pub enum PresenceState {
    Unknown = 0,
    Waiting = 1,
    Visible = 2,
    Pending = 3,
    Missing = 4,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct NodeObservation {
    pub name: String,
    pub state: PresenceState,
    pub instances: Option<u32>,
    pub last_seen_unix_ns: Option<u64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PresenceSnapshot {
    pub observed_unix_ns: u64,
    pub nodes: Vec<NodeObservation>,
    pub deferred_nodes: usize,
}

#[derive(Default)]
struct History {
    last_seen_unix_ns: Option<u64>,
    absent_since: Option<Instant>,
}

impl History {
    fn observe(&mut self, count: Option<u32>, now: Instant, unix_ns: u64) -> PresenceState {
        // A local wall clock correction must never place last_seen in the future.
        self.last_seen_unix_ns = self.last_seen_unix_ns.map(|seen| seen.min(unix_ns));
        match count {
            None => {
                self.absent_since = None;
                PresenceState::Unknown
            }
            Some(0) if self.last_seen_unix_ns.is_none() => PresenceState::Waiting,
            Some(0) if self.absent_since.is_some() => PresenceState::Missing,
            Some(0) => {
                self.absent_since = Some(now);
                PresenceState::Pending
            }
            Some(_) => {
                self.absent_since = None;
                self.last_seen_unix_ns = Some(unix_ns);
                PresenceState::Visible
            }
        }
    }
}

pub(super) struct Presence {
    history: BTreeMap<String, History>,
    previous_poll: Option<Instant>,
    stale_after: Duration,
}

impl Presence {
    pub(super) fn new(literals: impl Iterator<Item = String>) -> Self {
        Self {
            history: literals.map(|name| (name, History::default())).collect(),
            previous_poll: None,
            stale_after: Duration::from_secs(3) * STALE_INTERVALS,
        }
    }

    pub(super) fn set_interval(&mut self, interval: Duration) {
        self.stale_after = interval * STALE_INTERVALS;
    }

    pub(super) fn observe(
        &mut self,
        selected: Option<&BTreeMap<String, usize>>,
    ) -> PresenceSnapshot {
        let now = Instant::now();
        let observed = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default();
        self.observe_at(selected, now, observed.as_nanos() as u64)
    }

    fn observe_at(
        &mut self,
        selected: Option<&BTreeMap<String, usize>>,
        now: Instant,
        observed_unix_ns: u64,
    ) -> PresenceSnapshot {
        if self
            .previous_poll
            .replace(now)
            .is_some_and(|previous| now.saturating_duration_since(previous) >= self.stale_after)
        {
            // An observer stall breaks continuity just like failed discovery.
            for history in self.history.values_mut() {
                history.absent_since = None;
            }
        }
        let mut deferred_nodes = 0;
        if let Some(selected) = selected {
            // Resolved literals always occur in the plan, even with zero instances.
            // A wildcard thus occupies one slot for at least five minutes. A
            // continuing absence frees its slot before admitting new names.
            self.history.retain(|name, history| {
                selected.contains_key(name)
                    || history
                        .absent_since
                        .is_none_or(|start| now.saturating_duration_since(start) < WILDCARD_GRACE)
            });
            for name in selected.keys() {
                if self.history.contains_key(name) {
                    continue;
                }
                if self.history.len() == MAX_NODES || name.len() > MAX_NODE_BYTES {
                    deferred_nodes += 1;
                } else {
                    self.history.insert(name.clone(), History::default());
                }
            }
        }
        let nodes = self
            .history
            .iter_mut()
            .map(|(name, history)| {
                // A missing wildcard in a valid snapshot has zero instances.
                // A missing snapshot provides no count at all.
                let instances =
                    selected.map(|counts| counts.get(name).copied().unwrap_or(0) as u32);
                NodeObservation {
                    name: name.clone(),
                    state: history.observe(instances, now, observed_unix_ns),
                    instances,
                    last_seen_unix_ns: history.last_seen_unix_ns,
                }
            })
            .collect();
        PresenceSnapshot {
            observed_unix_ns,
            nodes,
            deferred_nodes,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use PresenceState::*;

    #[test]
    fn failed_discovery_and_stale_poll_gaps_break_absence_streaks() {
        let mut presence = Presence::new(["/planner".to_owned()].into_iter());
        presence.set_interval(Duration::from_millis(100));
        let start = Instant::now();
        let mut poll = |millis, count: Option<usize>, expected, last_seen| {
            let nodes = count.map(|n| BTreeMap::from([("/planner".into(), n)]));
            let sample = presence.observe_at(
                nodes.as_ref(),
                start + Duration::from_millis(millis),
                millis,
            );
            let row = &sample.nodes[0];
            assert_eq!(row.state, expected);
            assert_eq!(row.instances, count.map(|n| n as u32));
            assert_eq!(row.last_seen_unix_ns, last_seen);
        };
        poll(100, Some(0), Waiting, None);
        poll(200, None, Unknown, None);
        poll(300, Some(0), Waiting, None);
        poll(400, Some(2), Visible, Some(400));
        poll(500, Some(1), Visible, Some(500));
        poll(600, Some(0), Pending, Some(500));
        poll(700, None, Unknown, Some(500));
        poll(800, Some(0), Pending, Some(500));
        poll(1100, Some(0), Pending, Some(500));
        poll(1399, Some(0), Missing, Some(500));
        poll(1499, Some(0), Missing, Some(500));
        poll(1599, None, Unknown, Some(500));
        poll(1699, Some(0), Pending, Some(500));
        poll(1799, Some(1), Visible, Some(1799));
    }

    #[test]
    fn wall_clock_corrections_do_not_age_out_a_wildcard_or_report_future_sightings() {
        let mut presence = Presence::new(std::iter::empty());
        let start = Instant::now();
        let visible = BTreeMap::from([("/scan".into(), 1)]);
        let absent = BTreeMap::new();
        presence.observe_at(Some(&visible), start, 10_000);
        let rollback = presence.observe_at(Some(&absent), start + Duration::from_secs(1), 5_000);
        assert_eq!(rollback.nodes[0].last_seen_unix_ns, Some(5_000));
        assert_eq!(rollback.nodes[0].state, Pending);
        let jumped = presence.observe_at(
            Some(&absent),
            start + Duration::from_secs(2),
            1_000_000_000_000,
        );
        assert_eq!(jumped.nodes[0].state, Missing);
        assert_eq!(jumped.nodes[0].last_seen_unix_ns, Some(5_000));
    }

    #[test]
    fn a_stalled_observer_cannot_retire_a_wildcard_and_recovery_clears_absence() {
        let mut presence = Presence::new(std::iter::empty());
        let start = Instant::now();
        let visible = BTreeMap::from([("/lidar".into(), 1)]);
        let empty = BTreeMap::new();
        let mut poll = |seconds, nodes| {
            let now = start + Duration::from_secs(seconds);
            presence.observe_at(Some(nodes), now, seconds + 1).nodes[0].state
        };
        assert_eq!(poll(0, &visible), Visible);
        assert_eq!(poll(3, &empty), Pending);
        assert_eq!(poll(6, &empty), Missing);
        assert_eq!(poll(600, &empty), Pending);
        assert_eq!(poll(603, &visible), Visible);
        assert_eq!(poll(606, &empty), Pending);
    }

    #[test]
    fn only_continuously_absent_wildcards_retire_and_free_slots_at_the_grace_boundary() {
        let literal = "/fixed".to_string();
        let mut presence = Presence::new([literal.clone()].into_iter());
        presence.set_interval(Duration::from_secs(20));
        let start = Instant::now();
        let mut initial: BTreeMap<_, _> =
            (1..MAX_NODES).map(|i| (format!("/n{i:02}"), 1)).collect();
        initial.insert(literal.clone(), 1);
        let mut poll = |seconds, nodes| {
            presence.observe_at(nodes, start + Duration::from_secs(seconds), seconds + 10)
        };
        assert_eq!(poll(0, Some(&initial)).nodes.len(), MAX_NODES);
        let mut next = initial.clone();
        next.insert(literal, 0);
        next.remove("/n01");
        next.insert("/b".to_string(), 1);
        next.insert("/a".to_string(), 1);
        let first = poll(20, Some(&next));
        assert_eq!(first.nodes.len(), MAX_NODES);
        assert_eq!(first.deferred_nodes, 2);
        assert_eq!(first.nodes[1].name, "/n01");
        assert_eq!(first.nodes[1].state, Pending);
        // The graph fails while the wildcard is missing. The clock must restart.
        for seconds in (40..300).step_by(20) {
            let sample = poll(seconds, Some(&next));
            assert_eq!(sample.nodes[1].state, Missing);
            assert_eq!(sample.deferred_nodes, 2);
        }
        assert_eq!(poll(300, None).nodes[1].state, Unknown);
        assert_eq!(poll(320, Some(&next)).nodes[1].state, Pending);
        for seconds in (340..620).step_by(20) {
            assert_eq!(poll(seconds, Some(&next)).deferred_nodes, 2);
        }
        assert_eq!(poll(619, Some(&next)).deferred_nodes, 2);
        let expired = poll(620, Some(&next));
        assert_eq!(expired.deferred_nodes, 1);
        assert_eq!(expired.nodes.len(), MAX_NODES);
        assert_eq!(expired.nodes[0].name, "/a");
        assert_eq!(expired.nodes[0].state, Visible);
        assert_eq!(expired.nodes[1].name, "/fixed");
        assert_eq!(expired.nodes[1].state, Missing);
        assert!(
            !expired
                .nodes
                .iter()
                .any(|n| n.name == "/n01" || n.name == "/b")
        );
    }
}
