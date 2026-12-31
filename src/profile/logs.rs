// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Log decisions depend only on the ROS severity and the logger, never on a log body.
use super::{Logs, selection::matches};
use serde::{Deserialize, Serialize};

#[derive(Debug, Copy, Clone, Eq, PartialEq, Ord, PartialOrd, Serialize, Deserialize)]
#[serde(rename_all = "UPPERCASE")]
#[repr(u32)]
pub enum Severity {
    Debug = 10,
    Info = 20,
    Warn = 30,
    Error = 40,
    Fatal = 50,
}

impl Severity {
    pub fn from_ros(value: u32) -> Option<Self> {
        [
            Self::Debug,
            Self::Info,
            Self::Warn,
            Self::Error,
            Self::Fatal,
        ]
        .into_iter()
        .find(|level| *level as u32 == value)
    }

    pub fn otel(self) -> (i32, &'static str) {
        match self {
            Self::Debug => (5, "DEBUG"),
            Self::Info => (9, "INFO"),
            Self::Warn => (13, "WARN"),
            Self::Error => (17, "ERROR"),
            Self::Fatal => (21, "FATAL"),
        }
    }
}

impl Logs {
    /// None distinguishes unclassifiable metadata from ordinary policy exclusions.
    pub(super) fn allows(&self, name: &str, level: u32) -> Option<bool> {
        if !self.enabled {
            return Some(false);
        }
        if name.len() > 1024
            || name.chars().any(char::is_control)
            || name.split('.').any(str::is_empty)
        {
            return None;
        }
        let hit = |rule: &String| matches(rule, name, '.');
        Some(
            Severity::from_ros(level)? >= self.min_severity?
                && self.loggers.include.iter().any(hit)
                && !self.loggers.exclude.iter().any(hit),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::super::parse;

    #[test]
    fn log_decisions_respect_floor_exclusions_and_dotted_boundaries() {
        let policy = parse(
            r#"version: 1
logs:
  enabled: true
  min_severity: WARN
  loggers:
    include: ["robot1.nav.**", "base.*.controller"]
    exclude: ["robot1.nav.debug.**", "robot1.nav.*.noisy"]
"#,
        )
        .unwrap()
        .logs;
        for (level, accept) in [(10, false), (20, false), (30, true), (40, true), (50, true)] {
            assert_eq!(policy.allows("robot1.nav", level), Some(accept));
        }
        for name in [
            "robot1.nav.planner",
            "base.cmd.controller",
            "robot1.nav.debugger",
        ] {
            assert_eq!(policy.allows(name, 30), Some(true));
        }
        for name in [
            "robot1.nav.debug",
            "robot1.nav.local.noisy",
            "robot10.nav",
            "base.a.b.controller",
        ] {
            assert_eq!(policy.allows(name, 50), Some(false));
        }
        for name in [
            "",
            "robot1.nav.",
            "robot1.nav..test",
            "robot1.nav.\n",
            &"a".repeat(1025),
        ] {
            assert_eq!(policy.allows(name, 30), None);
        }
        for level in [0, 29, 31, 60, u32::MAX] {
            assert_eq!(policy.allows("robot1.nav", level), None);
        }
        assert_eq!(
            parse("version: 1").unwrap().logs.allows("robot1.nav", 50),
            Some(false)
        );
    }
}
