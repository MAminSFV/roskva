// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Stateful admission over the same resolved topic names as offline preview.
use super::Profile;
use super::presence::{Presence, PresenceSnapshot};
use super::selection::{self, Graph, MAX_TOPIC_BYTES, MAX_TOPICS, supported_types};
use serde::Serialize;
use std::collections::BTreeMap;
use std::time::Duration;

// The agent keeps cumulative counters and histograms until shutdown. A rolling
// window alone could exhaust its series budget during a long observation.
const MAX_DISTINCT_TOPICS: usize = 64;

#[derive(PartialEq)]
enum Slot {
    Literal,
    Present,
    AbsentOnce,
    Retired,
}

pub(super) struct Live {
    initialized: bool,
    slots: BTreeMap<String, Slot>,
    presence: Presence,
}

#[derive(Debug, Serialize)]
pub(super) struct Update {
    pub(super) topics: BTreeMap<String, Vec<String>>,
    pub(super) deferred: usize,
    pub(super) presence: PresenceSnapshot,
}

impl Live {
    pub(super) fn new(profile: &Profile) -> Result<Self, String> {
        let literals = selection::resolve(profile, None)?;
        Ok(Self {
            initialized: false,
            presence: Presence::new(literals.nodes.into_keys()),
            slots: literals
                .topics
                .into_keys()
                .map(|name| (name, Slot::Literal))
                .collect(),
        })
    }

    pub(super) fn set_interval(&mut self, interval: Duration) {
        self.presence.set_interval(interval);
    }

    pub(super) fn unavailable(&mut self) -> PresenceSnapshot {
        self.presence.observe(None)
    }

    pub(super) fn reconcile(&mut self, profile: &Profile, graph: Graph) -> Result<Update, String> {
        // Complete all fallible checks before advancing an absence streak.
        let plan = selection::candidates(profile, Some(graph))?;
        if !self.initialized {
            plan.check_limits()?;
            self.initialized = true;
        }
        let mut pending = plan.topics;
        let mut deferred = 0;
        let mut blocked_literals = 0;
        pending.retain(|name, types| {
            if name.len() <= MAX_TOPIC_BYTES && supported_types(types) {
                return true;
            }
            // An unsupported type change invalidates the previous reader now.
            if let Some(slot) = self.slots.get_mut(name) {
                if *slot == Slot::Literal {
                    blocked_literals += 1;
                } else {
                    *slot = Slot::Retired;
                }
            }
            deferred += 1;
            false
        });

        // Existing readers and waiting literal names have priority over new
        // wildcard matches, including during a single missing snapshot.
        let mut topics = BTreeMap::new();
        for (name, slot) in &mut self.slots {
            if *slot == Slot::Retired {
                continue;
            }
            if let Some(types) = pending.remove(name) {
                if *slot != Slot::Literal {
                    *slot = Slot::Present;
                }
                topics.insert(name.clone(), types);
            } else if *slot == Slot::Present {
                *slot = Slot::AbsentOnce;
                topics.insert(name.clone(), Vec::new());
            } else if *slot == Slot::AbsentOnce {
                *slot = Slot::Retired;
            }
        }

        // BTreeMap order makes admission independent of discovery enumeration.
        for (name, types) in pending {
            if topics.len() + blocked_literals >= MAX_TOPICS
                || (self.slots.len() == MAX_DISTINCT_TOPICS && !self.slots.contains_key(&name))
            {
                deferred += 1;
                continue;
            }
            self.slots.insert(name.clone(), Slot::Present);
            topics.insert(name, types);
        }
        let presence = self.presence.observe(Some(&plan.nodes));
        Ok(Update {
            topics,
            deferred,
            presence,
        })
    }
}

#[cfg(test)]
mod tests;
