// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use super::*;

#[test]
fn closed_schema_accepts_exactly_one_document() {
    for (text, why) in [
        ("", "version"),
        ("{}", "version"),
        ("version: 2", "version"),
        ("version: '1'", "version"),
        ("version: 1\nversion: 1", "duplicate"),
        (
            "version: 1\nnodes: {include: [], 'include': [/a]}",
            "duplicate",
        ),
        ("version: 1\nnodes: {exclude: /foo}", "nodes.exclude"),
        (
            "version: 1\nlogs: {enabled: true, enabled: false}",
            "duplicate",
        ),
        ("version: 1\nlogs: {logger: {}}", "logger"),
        ("version: 1\nnodes: {includes: []}", "includes"),
        ("version: 1\ntopic: {}", "topic"),
        ("version: 1\n---\nversion: 1", "one YAML"),
        ("version: 1\0\nlogs: {}", "NUL"),
        ("version: 1\nnodes: !!map {}", "tags"),
        ("version: 1\ntopics: {include: !data [/foo]}", "tags"),
        ("version: !unknown 1", "tags"),
        ("version: 1\nnodes: &base {}\ntopics: *base", "anchors"),
        ("version: 1\nnodes: {<<: {include: [/a]}}", "<<"),
        ("version: 1\ntopics: {include: [[/a]]}", "string patterns"),
        ("version: 1\nnodes: {include: [", "line"),
    ] {
        let error = parse(text).unwrap_err();
        assert!(error.contains(why), "{text:?} -> {error}");
    }
    let deep = format!("version: 1\nnodes: {}", "[".repeat(10000));
    assert!(parse(&deep).is_err());
    assert!(parse("---\nversion: 1 # minimal\n...").is_ok());
}

#[test]
fn input_and_selector_boundaries() {
    let mut input = String::from("version: 1");
    input.push_str(&" ".repeat(MAX_PROFILE_BYTES - input.len()));
    assert!(parse(&input).is_ok());
    input.push(' ');
    assert!(parse(&input).is_err());
    let list = |items: &str| parse(&format!("version: 1\nnodes: {{include: [{items}]}}"));
    for value in [format!("/{}", "x".repeat(255)), "/a".repeat(32)] {
        assert!(list(&value).is_ok());
        assert!(list(&format!("{value}/b")).is_err());
    }
    assert!(list(&format!("/{}", "x".repeat(256))).is_err());
    assert!(list(&["/a"; 128].join(", ")).is_ok());
    assert!(list(&["/a"; 129].join(", ")).is_err());
}

#[test]
fn namespaces_are_literal_and_special_topics_are_reserved() {
    for value in [
        "relative", "/", "/a/", "//x", "/2x", "/a/3", "/a-b", "/a*", "/***", "/a/.*", "/α",
    ] {
        let text = format!("version: 1\nnodes: {{include: ['{value}']}}");
        let error = parse(&text).unwrap_err();
        assert!(
            error.contains("line 2") && error.contains("nodes.include"),
            "{error}"
        );
    }
    for entry in [
        "namespaces: {exclude: ['/r/**']}",
        "topics: {include: [/rosout]}",
        "topics: {include: [/robot/reset/_service_event]}",
    ] {
        assert!(parse(&format!("version: 1\n{entry}")).is_err());
    }
    let profile =
        parse("version: 1\nnamespaces: {exclude: [/a]}\ntopics: {exclude: [/rosout]}").unwrap();
    assert_eq!(profile.namespaces.include, ["/"]);
    assert!(
        parse("version: 1\nnamespaces: {include: []}")
            .unwrap()
            .namespaces
            .include
            .is_empty()
    );
}

#[test]
fn wildcard_patterns_require_yaml_quotes_for_both_lists() {
    for (section, prefix, selector) in [
        ("nodes", "nodes:", "/robot/*"),
        ("topics", "topics:", "/**/scan"),
        (
            "logs.loggers",
            "logs:\n  enabled: false\n  loggers:",
            "robot.nav.**",
        ),
    ] {
        for rule in ["include", "exclude"] {
            let input = |value: &str| format!("version: 1\n{prefix} {{{rule}: [{value}]}}");
            let err = parse(&input(selector)).unwrap_err();
            assert!(
                err.contains(&format!("{section}.{rule}")) && err.contains("quote"),
                "{err}"
            );
            for quote in ['\'', '"'] {
                assert!(parse(&input(&format!("{quote}{selector}{quote}"))).is_ok());
            }
        }
    }
}

#[test]
fn logs_require_explicit_consent_and_scope() {
    for text in ["version: 1", "version: 1\nlogs: {enabled: false}"] {
        assert!(!parse(text).unwrap().logs.enabled);
    }
    for settings in [
        "{}",
        "{enabled: 'true'}",
        "{enabled: yes}",
        "{enabled: true, loggers: {include: ['**']}}",
        "{enabled: true, min_severity: INFO}",
        "{enabled: true, min_severity: DEBUG, loggers: {include: []}}",
        "{enabled: false, min_severity: WARNING}",
    ] {
        assert!(parse(&format!("version: 1\nlogs: {settings}")).is_err());
    }
    let logs = |level: &str, pattern: &str| {
        parse(&format!(
            "version: 1\nlogs:\n  enabled: true\n  min_severity: {level}\n  loggers:\n    include: [{pattern}]"
        ))
    };
    for level in ["DEBUG", "INFO", "WARN", "ERROR", "FATAL"] {
        let policy = logs(level, "'robot.nav-2.**'").unwrap().logs;
        assert!(policy.enabled);
        assert_eq!(serde_json::to_value(policy).unwrap()["min_severity"], level);
    }
    for scalar in ["null", "Null", "true", "123", "-1", "1.1", "0x12"] {
        assert!(logs("INFO", scalar).is_err(), "{scalar}");
        assert!(logs("INFO", &format!("'{scalar}'")).is_ok());
    }
    for pattern in [
        "false",
        "'robot..a'",
        "'robot/nav'",
        "'a**'",
        "'*.b.'",
        "''",
    ] {
        assert!(logs("INFO", pattern).is_err(), "{pattern}");
    }
}
