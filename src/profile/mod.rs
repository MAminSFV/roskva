// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Shared profile engine. No ROS, export configuration, or transport dependencies.
mod ffi;
mod live;
mod logs;
mod presence;
mod selection;
mod yaml;

use selection::Graph;
use serde::{Deserialize, Serialize};
use std::io::{self, Read};
use yaml::parse;

const MAX_PROFILE_BYTES: usize = 64 * 1024;
const MAX_PREVIEW_BYTES: usize = 4 * 1024 * 1024;

#[derive(Debug, Default, Serialize)]
struct Rules {
    include: Vec<String>,
    exclude: Vec<String>,
}

#[derive(Debug, Default, Serialize)]
struct Logs {
    enabled: bool,
    min_severity: Option<Severity>,
    loggers: Rules,
}

pub use logs::Severity;
pub use presence::{NodeObservation, PresenceState, STALE_CODE, STALE_INTERVALS};
pub use selection::{MAX_DISCOVERED, MAX_NODE_BYTES, MAX_NODES};

pub const PROFILE_PROTOCOL: u32 = 1;
pub const POLL_INTERVAL_NS: std::ops::RangeInclusive<u64> = 100_000_000..=20_000_000_000;

#[derive(Debug)]
struct Profile {
    namespaces: Rules,
    nodes: Rules,
    topics: Rules,
    logs: Logs,
}

fn valid_segment(segment: &str) -> bool {
    !segment.is_empty()
        && !segment.as_bytes()[0].is_ascii_digit()
        && segment
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_')
}

pub fn valid_name(name: &str) -> bool {
    name.strip_prefix('/')
        .is_some_and(|path| path.split('/').all(valid_segment))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Preview {
    yaml: String,
    graph: Graph,
}

#[derive(Serialize)]
struct Limits {
    nodes: usize,
    topics: usize,
}

#[derive(Serialize)]
struct Report {
    limits: Limits,
    logs: Logs,
    #[serde(flatten)]
    plan: selection::Plan,
}

fn report(yaml: &str, graph: Option<Graph>) -> Result<Report, String> {
    let profile = parse(yaml)?;
    let plan = selection::resolve(&profile, graph)?;
    Ok(Report {
        limits: Limits {
            nodes: selection::MAX_NODES,
            topics: selection::MAX_TOPICS,
        },
        logs: profile.logs,
        plan,
    })
}

type Error = Box<dyn std::error::Error + Send + Sync>;

pub fn command(action: &str) -> Result<(), Error> {
    let output = evaluate(action, io::stdin().lock())?;
    println!("{}", serde_json::to_string(&output)?);
    Ok(())
}

fn evaluate(action: &str, reader: impl Read) -> Result<Report, Error> {
    let limit = match action {
        "validate" => MAX_PROFILE_BYTES,
        "preview" => MAX_PREVIEW_BYTES,
        _ => return Err("expected profile validate or profile preview".into()),
    };
    let mut input = String::new();
    reader.take(limit as u64 + 1).read_to_string(&mut input)?;
    if input.len() > limit {
        return Err(format!("profile {action} input exceeds {limit} bytes").into());
    }
    let output = if action == "validate" {
        report(&input, None)?
    } else {
        let request: Preview = serde_json::from_str(&input)?;
        report(&request.yaml, Some(request.graph))?
    };
    Ok(output)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ingress_limits_and_contract() {
        for (action, limit, text) in [
            ("validate", MAX_PROFILE_BYTES, "version: 1"),
            (
                "preview",
                MAX_PREVIEW_BYTES,
                r#"{"yaml":"version: 1","graph":{"nodes":[],"topics":{}}}"#,
            ),
        ] {
            let mut bytes = text.as_bytes().to_vec();
            bytes.resize(limit, b' ');
            let result = evaluate(action, bytes.as_slice()).unwrap();
            assert!(!result.logs.enabled);
            bytes.push(b' ');
            assert!(evaluate(action, bytes.as_slice()).is_err());
        }
        for malformed in [
            r#"{"yaml":"version: 1"}"#,
            r#"{"yaml":"version: 1","graph":{"nodes":[],"topics":{},"extra":1}}"#,
            r#"{"yaml":"version: 1","graph":{"nodes":[42],"topics":{}}}"#,
        ] {
            assert!(evaluate("preview", malformed.as_bytes()).is_err());
        }
        assert!(evaluate("invalid", io::empty()).is_err());
        assert!(evaluate("validate", [0xff].as_slice()).is_err());
    }
}
