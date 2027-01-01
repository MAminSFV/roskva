// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! A complete observation is delivered or dropped as one bounded frame.
use super::valid_stamp;
use roskva_profile::profile::{
    MAX_DISCOVERED, MAX_NODE_BYTES, MAX_NODES, NodeObservation, POLL_INTERVAL_NS, PresenceState,
    Severity, valid_name,
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ProfilePoll {
    pub observed_unix_ns: u64,
    pub interval_ns: u64,
    pub graph_available: bool,
    pub deferred_nodes: usize,
    pub logs_enabled: bool,
    pub log_min_severity: u32,
    pub nodes: Vec<NodeObservation>,
}

impl ProfilePoll {
    pub(super) fn valid(&self) -> bool {
        let valid_logs = if self.logs_enabled {
            Severity::from_ros(self.log_min_severity).is_some()
        } else {
            self.log_min_severity == 0
        };
        if !valid_stamp(self.observed_unix_ns)
            || !POLL_INTERVAL_NS.contains(&self.interval_ns)
            || self.nodes.len() > MAX_NODES
            || self.deferred_nodes > MAX_DISCOVERED
            || (!self.graph_available && self.deferred_nodes != 0)
            || !valid_logs
        {
            return false;
        }
        let mut names = BTreeSet::new();
        // Each deferred name consumes at least one discovered entry. Waiting
        // literals and absent rows consume no entries in this graph.
        let mut total = self.deferred_nodes;
        for node in &self.nodes {
            if node.name.len() > MAX_NODE_BYTES
                || !valid_name(&node.name)
                || !names.insert(&node.name)
                || node
                    .last_seen_unix_ns
                    .is_some_and(|ns| ns == 0 || ns > self.observed_unix_ns)
                || self.graph_available == (node.state == PresenceState::Unknown)
            {
                return false;
            }
            match (node.state, node.instances, node.last_seen_unix_ns) {
                (PresenceState::Waiting, Some(0), None)
                | (PresenceState::Pending | PresenceState::Missing, Some(0), Some(_))
                | (PresenceState::Unknown, None, _) => {}
                (PresenceState::Visible, Some(count), Some(stamp))
                    if count > 0 && stamp == self.observed_unix_ns =>
                {
                    total = total.saturating_add(count as usize);
                }
                _ => return false,
            }
        }
        total <= MAX_DISCOVERED
    }
}
