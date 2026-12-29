// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use crate::input::Phase;
use std::collections::HashMap;
use std::time::{Duration, Instant};

#[derive(Clone, Copy, PartialEq)]
pub struct Stamp {
    pub epoch: u64,
    pub nanos: u64,
}
#[derive(Clone, Copy)]
enum State {
    Half(Phase, Stamp),
    Invalid,
    Done(Stamp, Stamp),
}
pub enum Result {
    Pending,
    Duplicate,
    Discard(&'static str),
    Complete { start: u64, duration: u64 },
}
type Key = (String, String, i64);
pub struct Correlator {
    keys: HashMap<Key, (Instant, State)>,
    pub retention: Duration,
    limit: usize,
    expired_on_arrival: u64,
}
impl Correlator {
    pub fn new(retention: Duration, limit: usize) -> Self {
        Self {
            keys: HashMap::new(),
            retention,
            limit,
            expired_on_arrival: 0,
        }
    }
    pub fn expire(&mut self, now: Instant) -> u64 {
        let mut incomplete = std::mem::take(&mut self.expired_on_arrival);
        self.keys.retain(|_, (deadline, state)| {
            if now < *deadline {
                return true;
            }
            incomplete += u64::from(matches!(state, State::Half(..)));
            false
        });
        incomplete
    }
    pub fn push(&mut self, key: Key, phase: Phase, stamp: Stamp, now: Instant) -> Result {
        if self
            .keys
            .get(&key)
            .is_some_and(|(deadline, _)| now >= *deadline)
            && matches!(self.keys.remove(&key), Some((_, State::Half(..))))
        {
            self.expired_on_arrival += 1;
        }
        let Some((_, state)) = self.keys.get_mut(&key) else {
            if self.keys.len() >= self.limit {
                return Result::Discard("service_capacity");
            }
            self.keys
                .insert(key, (now + self.retention, State::Half(phase, stamp)));
            return Result::Pending;
        };
        match *state {
            State::Invalid => Result::Discard("invalidated"),
            State::Done(req, res) => {
                let expected = if phase == Phase::Request { req } else { res };
                if stamp == expected {
                    Result::Duplicate
                } else {
                    Result::Discard("late_conflict")
                }
            }
            State::Half(previous, first) if previous == phase => {
                if first == stamp {
                    return Result::Duplicate;
                }
                *state = State::Invalid;
                Result::Discard("service_conflict")
            }
            State::Half(_, first) => {
                let (req, res) = if phase == Phase::Request {
                    (stamp, first)
                } else {
                    (first, stamp)
                };
                if req.epoch != res.epoch || res.nanos < req.nanos {
                    *state = State::Invalid;
                    return Result::Discard("service_clock");
                }
                *state = State::Done(req, res);
                Result::Complete {
                    start: req.nanos,
                    duration: res.nanos - req.nanos,
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn key() -> Key {
        ("/add".into(), "client".into(), 9)
    }
    fn ts(nanos: u64) -> Stamp {
        Stamp { epoch: 1, nanos }
    }
    #[test]
    fn stale_response_starts_a_new_interval_between_cleanup_ticks() {
        let mut c = Correlator::new(Duration::from_secs(1), 1);
        let first = Instant::now();
        let deadline = first + Duration::from_secs(1);
        assert!(matches!(
            c.push(key(), Phase::Request, ts(5), first),
            Result::Pending
        ));
        assert!(matches!(
            c.push(key(), Phase::Response, ts(8), deadline),
            Result::Pending
        ));
        assert_eq!(c.expire(deadline), 1);
        assert_eq!(c.expire(deadline), 0);
        assert!(matches!(
            c.push(key(), Phase::Request, ts(7), deadline),
            Result::Complete { duration: 1, .. }
        ));
    }
    #[test]
    fn first_pair_final_and_order_independent() {
        for (first, second) in [
            (Phase::Request, Phase::Response),
            (Phase::Response, Phase::Request),
        ] {
            let mut c = Correlator::new(Duration::from_secs(1), 4);
            let now = Instant::now();
            let time = |phase| {
                if phase == Phase::Request {
                    ts(6)
                } else {
                    ts(11)
                }
            };
            assert!(matches!(
                c.push(key(), first, time(first), now),
                Result::Pending
            ));
            assert!(matches!(
                c.push(key(), first, time(first), now),
                Result::Duplicate
            ));
            assert!(matches!(
                c.push(key(), second, time(second), now),
                Result::Complete {
                    start: 6,
                    duration: 5
                }
            ));
            assert!(matches!(
                c.push(key(), first, ts(30), now),
                Result::Discard("late_conflict")
            ));
        }
    }
    #[test]
    fn invalidated_and_expired_keys_never_join_old_evidence() {
        let mut c = Correlator::new(Duration::from_secs(1), 1);
        let now = Instant::now();
        c.push(key(), Phase::Request, ts(1), now);
        assert!(matches!(
            c.push(key(), Phase::Request, ts(2), now),
            Result::Discard("service_conflict")
        ));
        assert!(matches!(
            c.push(key(), Phase::Response, ts(3), now),
            Result::Discard("invalidated")
        ));
        c.expire(now + Duration::from_secs(1));
        c.push(key(), Phase::Request, ts(9), now);
        assert!(matches!(
            c.push(key(), Phase::Response, ts(8), now),
            Result::Discard("service_clock")
        ));
    }
}
