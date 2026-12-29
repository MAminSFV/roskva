// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! On-demand operator diagnostics. Callback counts describe records admitted by this agent.
use crate::input::{Boundary, Kind};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::io::{BufReader, Write};
use std::net::{Ipv4Addr, TcpStream};
use std::time::{Duration, Instant};

pub const PREFIX: &[u8] = b"STATUS ";
pub type Reply = std::sync::mpsc::SyncSender<Vec<u8>>;
const MAX_PROCESSES: usize = 32;
const RETENTION: Duration = Duration::from_secs(60);

pub fn query(port: u16, token: &str) -> Result<(), crate::export::Error> {
    let timeout = Duration::from_secs(4);
    let mut socket = TcpStream::connect_timeout(&(Ipv4Addr::LOCALHOST, port).into(), timeout)?;
    socket.set_read_timeout(Some(timeout))?;
    socket.set_write_timeout(Some(timeout))?;
    socket.write_all(PREFIX)?;
    writeln!(socket, "{token}")?;
    let mut bytes = Vec::new();
    if !crate::input::line(&mut BufReader::new(socket), &mut bytes, 128 * 1024)? {
        return Err("local status unavailable or authentication refused".into());
    }
    let result: Value = serde_json::from_slice(&bytes)?;
    if result["schema"] != 1 {
        return Err("local agent returned an unsupported status response".into());
    }
    println!("{}", serde_json::to_string_pretty(&result)?);
    Ok(())
}

struct Counts {
    kinds: [u64; 3],
    first: Instant,
    last: Instant,
}

#[derive(Default)]
pub struct Activity {
    python: BTreeMap<String, Counts>,
    cpp: BTreeMap<String, Counts>,
    omitted: u64,
}

impl Activity {
    pub fn expire(&mut self, now: Instant) {
        for sources in [&mut self.python, &mut self.cpp] {
            sources.retain(|_, c| now.saturating_duration_since(c.last) < RETENTION);
        }
    }

    pub fn record(&mut self, process: &str, runtime: &str, boundary: &Boundary, kind: &Kind) {
        let full = self.python.len() + self.cpp.len() >= MAX_PROCESSES;
        let sources = match (runtime, boundary) {
            ("rclpy", Boundary::Invoke) => &mut self.python,
            ("rclcpp", Boundary::Dispatch) => &mut self.cpp,
            _ => {
                self.omitted = self.omitted.saturating_add(1);
                return;
            }
        };
        let now = Instant::now();
        let counts = if let Some(counts) = sources.get_mut(process) {
            counts
        } else {
            // Both bundled providers emit a decimal PID and a hex or decimal incarnation.
            // Other authenticated input can still be exported without entering local diagnostics.
            let valid = process.split_once('-').is_some_and(|(pid, incarnation)| {
                !pid.is_empty()
                    && pid.len() <= 10
                    && pid.bytes().all(|c| c.is_ascii_digit())
                    && !incarnation.is_empty()
                    && incarnation.len() <= 32
                    && incarnation.bytes().all(|c| c.is_ascii_hexdigit())
            });
            if full || !valid {
                self.omitted = self.omitted.saturating_add(1);
                return;
            }
            sources.entry(process.to_owned()).or_insert(Counts {
                kinds: [0; 3],
                first: now,
                last: now,
            })
        };
        counts.last = now;
        let count = &mut counts.kinds[match kind {
            Kind::Subscription => 0,
            Kind::Timer => 1,
            Kind::Service => 2,
        }];
        *count = count.saturating_add(1);
    }

    pub fn snapshot(&self) -> Value {
        let now = Instant::now();
        let mut rows = Vec::new();
        for (sources, runtime, boundary) in [
            (&self.python, "rclpy", "ros2.callback.invoke"),
            (&self.cpp, "rclcpp", "ros2.executor.dispatch"),
        ] {
            for (process, c) in sources {
                rows.push(json!({
                    "process":process, "runtime":runtime, "boundary":boundary,
                    "counts":{"subscription":c.kinds[0], "timer":c.kinds[1], "service":c.kinds[2]},
                    "first_record_age_ms":now.duration_since(c.first).as_millis(),
                    "last_record_age_ms":now.duration_since(c.last).as_millis()
                }));
            }
        }
        json!({"callbacks":rows, "callback_status_omitted_records":self.omitted,
               "callback_status_idle_retention_s":RETENTION.as_secs()})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn counts_and_expiry_keep_recent_processes_distinct() {
        let mut activity = Activity::default();
        for process in ["71-ab12", "72-123456"] {
            activity.record(process, "rclpy", &Boundary::Invoke, &Kind::Service);
        }
        activity.record("71-ab12", "rclpy", &Boundary::Invoke, &Kind::Subscription);
        let report = activity.snapshot();
        assert_eq!(
            report["callbacks"][0]["counts"],
            json!({"timer":0,"subscription":1,"service":1})
        );
        assert_eq!(report["callbacks"][1]["counts"]["service"], 1);
        activity.expire(Instant::now() + RETENTION);
        assert_eq!(activity.snapshot()["callbacks"], json!([]));
    }

    #[test]
    fn capacity_does_not_evict_or_disclose_other_input() {
        let mut activity = Activity::default();
        for pid in 1..=MAX_PROCESSES + 1 {
            activity.record(
                &format!("{pid}-12345"),
                "rclcpp",
                &Boundary::Dispatch,
                &Kind::Timer,
            );
        }
        activity.record("1-12345", "rclcpp", &Boundary::Dispatch, &Kind::Timer);
        activity.record("private-data", "rclpy", &Boundary::Invoke, &Kind::Timer);
        activity.record(
            "1-12345",
            "private-runtime",
            &Boundary::Invoke,
            &Kind::Timer,
        );
        let report = activity.snapshot();
        assert_eq!(report["callbacks"].as_array().unwrap().len(), MAX_PROCESSES);
        assert_eq!(report["callbacks"][0]["counts"]["timer"], 2);
        assert_eq!(report["callback_status_omitted_records"], 3);
        assert!(!report.to_string().contains("private"));
    }
}
