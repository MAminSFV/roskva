// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Decode only the fixed-depth v1 schema. Consume marked events directly so
//! duplicate keys, anchors, tags and unexpected nesting cannot be lost in a DOM.
use super::{Logs, MAX_PROFILE_BYTES, Profile, Rules, Severity, valid_segment};
use serde::{Deserialize, de::value::StrDeserializer};
use std::collections::HashSet;
use yaml_rust2::{
    Yaml,
    parser::{Event, Parser},
    scanner::{Marker, TScalarStyle},
};

const MAX_PATTERNS: usize = 128;
const MAX_PATTERN_BYTES: usize = 256;
const MAX_SEGMENTS: usize = 32;

type Result<T> = std::result::Result<T, String>;

struct Decoder<'a> {
    parser: Parser<std::str::Chars<'a>>,
    patterns: usize,
}

fn at(mark: Marker, message: &str) -> String {
    format!("line {}, column {}: {message}", mark.line(), mark.col() + 1)
}

pub(super) fn parse(text: &str) -> Result<Profile> {
    if text.len() > MAX_PROFILE_BYTES {
        return Err("profile exceeds 64 KiB".into());
    }
    if text.contains('\0') {
        return Err("NUL is forbidden in YAML".into());
    }
    let mut decoder = Decoder {
        parser: Parser::new_from_str(text),
        patterns: 0,
    };
    decoder.expect(Event::StreamStart, "expected YAML stream")?;
    decoder.expect(
        Event::DocumentStart,
        "expected version: 1 and profile mapping",
    )?;
    let mut version = false;
    let mut profile = Profile {
        namespaces: Rules {
            include: vec!["/".into()],
            ..Rules::default()
        },
        nodes: Rules::default(),
        topics: Rules::default(),
        logs: Logs::default(),
    };
    decoder.mapping("profile", |d, key, mark| {
        match key {
            "version" => {
                d.plain("version", &["1"])?;
                version = true;
            }
            "namespaces" => d.rules(key, &mut profile.namespaces)?,
            "nodes" => d.rules(key, &mut profile.nodes)?,
            "topics" => d.rules(key, &mut profile.topics)?,
            "logs" => profile.logs = d.logs()?,
            _ => return Err(at(mark, &format!("unknown profile key {key:?}, use version, namespaces, nodes, topics or logs"))),
        }
        Ok(())
    })?;
    if !version {
        return Err("missing required version: 1".into());
    }
    decoder.expect(Event::DocumentEnd, "expected end of profile")?;
    decoder.expect(Event::StreamEnd, "only one YAML document is allowed")?;
    Ok(profile)
}

impl Decoder<'_> {
    fn next(&mut self) -> Result<(Event, Marker)> {
        let (event, mark) = self
            .parser
            .next_token()
            .map_err(|e| at(*e.marker(), e.info()))?;
        match event {
            Event::Scalar(_, _, 0, None)
            | Event::MappingStart(0, None)
            | Event::SequenceStart(0, None) => {}
            Event::Scalar(..)
            | Event::MappingStart(..)
            | Event::SequenceStart(..)
            | Event::Alias(_) => return Err(at(mark, "remove tags, anchors and aliases")),
            _ => {}
        }
        Ok((event, mark))
    }

    fn expect(&mut self, expected: Event, message: &str) -> Result<Marker> {
        let (event, mark) = self.next()?;
        if event != expected {
            return Err(at(mark, message));
        }
        Ok(mark)
    }

    fn mapping(
        &mut self,
        field: &str,
        mut read: impl FnMut(&mut Self, &str, Marker) -> Result<()>,
    ) -> Result<Marker> {
        let start = self.expect(
            Event::MappingStart(0, None),
            &format!("{field} must be a mapping"),
        )?;
        let mut keys = HashSet::new();
        loop {
            let (event, mark) = self.next()?;
            match event {
                Event::MappingEnd => return Ok(start),
                Event::Scalar(key, ..) => {
                    if !keys.insert(key.clone()) {
                        return Err(at(mark, &format!("duplicate key {key:?} in {field}")));
                    }
                    read(self, &key, mark)?;
                }
                _ => return Err(at(mark, &format!("expected a key in {field}"))),
            }
        }
    }

    fn plain(&mut self, field: &str, allowed: &[&str]) -> Result<String> {
        let (event, mark) = self.next()?;
        if let Event::Scalar(value, TScalarStyle::Plain, ..) = event
            && allowed.contains(&value.as_str())
        {
            return Ok(value);
        }
        Err(at(
            mark,
            &format!("{field} must be unquoted {}", allowed.join(" or ")),
        ))
    }

    fn logs(&mut self) -> Result<Logs> {
        let mut enabled = None;
        let mut logs = Logs::default();
        let start = self.mapping("logs", |d, key, mark| {
            match key {
                "enabled" => enabled = Some(d.plain("logs.enabled", &["true", "false"])? == "true"),
                "min_severity" => {
                    let (value, loc) = d.next()?;
                    let Event::Scalar(s, ..) = value else {
                        return Err(at(loc, "expected logs.min_severity string"));
                    };
                    let scalar = StrDeserializer::<serde::de::value::Error>::new(&s);
                    logs.min_severity = Some(Severity::deserialize(scalar).map_err(|_| {
                        at(
                            loc,
                            "logs.min_severity must be DEBUG, INFO, WARN, ERROR or FATAL",
                        )
                    })?);
                }
                "loggers" => d.rules("logs.loggers", &mut logs.loggers)?,
                _ => {
                    return Err(at(
                        mark,
                        &format!("unknown logs key {key:?}, use enabled, min_severity or loggers"),
                    ));
                }
            }
            Ok(())
        })?;
        logs.enabled = enabled.ok_or_else(|| at(start, "set logs.enabled to true or false"))?;
        if logs.enabled && (logs.min_severity.is_none() || logs.loggers.include.is_empty()) {
            return Err(at(
                start,
                "enabled logs require logs.min_severity and nonempty logs.loggers.include",
            ));
        }
        Ok(logs)
    }

    fn rules(&mut self, field: &str, rules: &mut Rules) -> Result<()> {
        self.mapping(field, |d, key, mark| {
            let entries = match key {
                "include" => &mut rules.include,
                "exclude" => &mut rules.exclude,
                _ => {
                    return Err(at(
                        mark,
                        &format!("unknown {field} key {key:?}, use include or exclude"),
                    ));
                }
            };
            let path = format!("{field}.{key}");
            d.expect(
                Event::SequenceStart(0, None),
                &format!("{path} must be a list"),
            )?;
            entries.clear();
            loop {
                let (event, mark) = d.next()?;
                match event {
                    Event::SequenceEnd => return Ok(()),
                    Event::Scalar(value, style, ..) => {
                        d.patterns += 1;
                        if d.patterns > MAX_PATTERNS {
                            return Err(at(mark, "profile exceeds 128 selectors"));
                        }
                        if style == TScalarStyle::Plain
                            && (!matches!(Yaml::from_str(&value), Yaml::String(_))
                                || value.eq_ignore_ascii_case("null"))
                        {
                            return Err(at(
                                mark,
                                &format!("{path} requires strings, quote non-string scalars"),
                            ));
                        }
                        check_pattern(field, key, &value)
                            .map_err(|reason| at(mark, &format!("{path}: {reason}")))?;
                        if value.contains('*')
                            && !matches!(
                                style,
                                TScalarStyle::SingleQuoted | TScalarStyle::DoubleQuoted
                            )
                        {
                            return Err(at(mark, &format!("{path}: quote the wildcard pattern")));
                        }
                        entries.push(value);
                    }
                    _ => return Err(at(mark, &format!("{path} requires string patterns"))),
                }
            }
        })?;
        Ok(())
    }
}

fn check_pattern(field: &str, key: &str, value: &str) -> Result<()> {
    if value.len() > MAX_PATTERN_BYTES {
        return Err("pattern exceeds 256 bytes".into());
    }
    if field == "namespaces" && value == "/" {
        return Ok(());
    }
    let logger = field == "logs.loggers";
    let segments = if logger {
        value.split('.')
    } else {
        value
            .strip_prefix('/')
            .ok_or("use an absolute ROS name starting with /")?
            .split('/')
    };
    for (index, part) in segments.enumerate() {
        if index >= MAX_SEGMENTS {
            return Err("pattern exceeds 32 segments".into());
        }
        if field != "namespaces" && matches!(part, "*" | "**") {
            continue;
        }
        if logger {
            if part.is_empty()
                || !part
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
            {
                return Err("use dot-separated logger segments or whole-segment * and **".into());
            }
        } else if !valid_segment(part) {
            return Err(
                "use ROS identifier segments, with * or ** only as whole node or topic segments"
                    .into(),
            );
        }
    }
    if field == "topics"
        && key == "include"
        && (value == "/rosout" || value.ends_with("/_service_event"))
    {
        return Err("use the dedicated logs or service reader for this reserved topic".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests;
