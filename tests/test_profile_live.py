# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Positive and negative controls for the live profile qualification scorer."""
import unittest

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

from qualification.profile_live import Evidence, ProfileEvidence


def logs(scope="lab", logger="nav", body="allowed-warning", level=13):
    request = ExportLogsServiceRequest()
    resource = request.resource_logs.add()
    resource.resource.attributes.add(key="ros2.scope").value.string_value = scope
    records = resource.scope_logs.add().log_records
    for message, severity, text in [(body, level, "WARN"), ("allowed-error", 17, "ERROR")]:
        row = records.add(severity_number=severity, severity_text=text)
        row.attributes.add(key="ros2.logger").value.string_value = logger
        row.body.string_value = message
    return request.SerializeToString()


def metrics(topic="/scan", accepted=2, filtered=3, receipts=1):
    request = ExportMetricsServiceRequest()
    resource = request.resource_metrics.add()
    resource.resource.attributes.add(key="ros2.scope").value.string_value = "lab"
    signals = resource.scope_metrics.add().metrics
    count = signals.add(name="ros2.topic.observed.messages").sum.data_points.add(as_int=receipts)
    count.attributes.add(key="ros2.topic").value.string_value = topic
    events = signals.add(name="ros2.collection.events").sum
    for kind, n in [("accepted", accepted), ("filtered", filtered)]:
        point = events.data_points.add(as_int=n)
        point.attributes.add(key="reason").value.string_value = "profile_log_" + kind
    return request.SerializeToString()


def observation(poll, missing=False, logs=True):
    def row(name, state, last):
        return dict(name="/robot/" + name, instances=int(state == "visible"), state=state,
                    last_seen_unix_ns=last * 10**9 if last else None)

    planner = row("planner", "missing", 10) if missing else row("planner", "visible", poll)
    nodes = [planner, row("waiting", "waiting", None), row("nav/driver", "visible", poll)] if logs else []
    return dict(nodes=nodes, deferred_nodes=0, observed_unix_ns=poll * 10**9, interval_ns=250_000_000,
                fresh=True, graph_available=True, logs_enabled=logs, log_min_severity=30 if logs else 0)


def presence_metrics(obs, *, total=4, omit=None):
    request = ExportMetricsServiceRequest.FromString(metrics())
    signals = request.resource_metrics[0].scope_metrics[0].metrics

    def add(name, value, node=None):
        if name != omit:
            point = signals.add(name=name).gauge.data_points.add(as_double=value)
            if node:
                point.attributes.add(key="ros2.node").value.string_value = node
            elif name == "ros2.topic.last_receipt":
                point.attributes.add(key="ros2.topic").value.string_value = "/scan"

    add("ros2.graph.nodes", total)
    add("ros2.topic.last_receipt", 9.5)
    add("ros2.observer.last_poll", obs["observed_unix_ns"] / 1e9)
    add("ros2.observer.poll_interval", obs["interval_ns"] / 1e9)
    for field in ("fresh", "graph_available", "deferred_nodes", "logs_enabled", "log_min_severity"):
        add("ros2.observer." + field, int(obs[field]))
    for row in obs["nodes"]:
        code = {"waiting": 1, "visible": 2, "pending": 3, "missing": 4}[row["state"]]
        add("ros2.node.presence", code, row["name"])
        add("ros2.node.instances", row["instances"], row["name"])
        if row["last_seen_unix_ns"] is not None:
            add("ros2.node.last_seen", row["last_seen_unix_ns"] / 1e9, row["name"])
    return request.SerializeToString()


class PresenceScoringTests(unittest.TestCase):
    def setUp(self):
        self.configure(True)

    def configure(self, logs):
        self.profile = ProfileEvidence("/robot", logs)
        self.evidence = Evidence("lab", "/scan", "nav", ["sentinel"], logs, self.profile)

    def consume(self, sample, **kw):
        self.evidence.consume("/v1/metrics", presence_metrics(sample, **kw))

    def check(self, sample, after=0, missing=False):
        status = dict(resource={"ros2.scope": "lab"}, profile_protocol=1, observation=sample)
        self.profile.check_status(status, "lab", after, missing)

    def test_prior_phases_survive_later_batches_but_cannot_substitute_for_recovery(self):
        self.consume(observation(10))
        self.check(observation(10))
        self.consume(observation(12, missing=True))
        self.check(observation(12, missing=True), 10, missing=True)
        self.assertIsNone(self.profile.sample(10))
        self.consume(observation(14))
        self.assertEqual(self.profile.sample(12), (14, 14))
        self.assertEqual(self.profile.sample(10, missing=True), (12, 10))
        self.assertIsNone(self.profile.sample(12, missing=True))
        self.assertEqual(self.profile.sample(9, receipt_since=9), (14, 14))
        self.assertIsNone(self.profile.sample(10, missing=True, receipt_since=10))

    def test_receipt_must_be_in_a_matching_snapshot(self):
        self.consume(observation(12, missing=True), omit="ros2.topic.last_receipt")
        self.consume(observation(14))
        self.assertIsNone(self.profile.sample(9, missing=True, receipt_since=9))
        self.consume(observation(12, missing=True))
        self.assertEqual(self.profile.sample(9, missing=True, receipt_since=9), (12, 10))

    def test_same_poll_status_keeps_sub_microsecond_precision(self):
        stamp = 1_700_000_000_000_000_120
        obs = observation(1)
        obs["observed_unix_ns"] = stamp
        for row in obs["nodes"]:
            if row["last_seen_unix_ns"]:
                row["last_seen_unix_ns"] = stamp
        self.check(obs, after=1_700_000_000.0000002)
        with self.assertRaises(AssertionError):
            self.check(obs, after=1_700_000_000.0000005)

    def test_partial_or_unhealthy_polls_cannot_form_a_complete_observation(self):
        for field in ("ros2.node.last_seen", "ros2.node.presence", "ros2.node.instances",
                      "ros2.observer.last_poll", "ros2.observer.logs_enabled"):
            self.consume(observation(10), omit=field)
        self.consume(observation(10), total=3)
        for invalid in [dict(fresh=False), dict(graph_available=False), dict(interval_ns=1), dict(deferred_nodes=1),
                        dict(log_min_severity=20), dict(logs_enabled=False)]:
            obs = dict(observation(10), **invalid)
            self.consume(obs)
            with self.assertRaises(AssertionError):
                self.check(obs)
        self.assertIsNone(self.profile.sample(0))

    def test_wrong_node_state_instances_or_last_seen_cannot_prove_disappearance(self):
        for index, changes in [(0, dict(instances=1)), (0, dict(last_seen_unix_ns=12 * 10**9)),
                               (0, dict(state="pending")), (1, dict(last_seen_unix_ns=1)),
                               (2, dict(instances=2))]:
            obs = observation(12, missing=True)
            obs["nodes"][index].update(changes)
            self.consume(obs)
            with self.assertRaises(AssertionError):
                self.check(obs, missing=True)
        self.assertIsNone(self.profile.sample(0, missing=True))

    def test_unexpected_or_duplicate_nodes_fail_even_after_valid_evidence(self):
        self.consume(observation(10))
        for name in ("/unselected", "/robot/planner"):
            obs = observation(11)
            obs["nodes"][2]["name"] = name
            with self.assertRaises(AssertionError):
                self.consume(obs)
            with self.assertRaises(AssertionError):
                self.check(obs)

    def test_override_requires_no_selected_nodes_and_effective_logs_off(self):
        self.configure(False)
        self.consume(observation(10, logs=False), total=2)
        self.check(observation(10, logs=False))
        self.assertEqual(self.profile.sample(0), (10, None))
        with self.assertRaises(AssertionError):
            self.consume(observation(11))


class LiveProfileScoringTests(unittest.TestCase):
    def evidence(self, enabled=True):
        return Evidence("lab", "/scan", "nav", ["sentinel"], enabled)

    def test_positive_controls(self):
        enabled = self.evidence()
        enabled.consume("/v1/metrics", metrics())
        enabled.consume("/v1/logs", logs())
        enabled.finish()
        disabled = self.evidence(False)
        disabled.consume("/v1/metrics", metrics(accepted=0, filtered=0))
        disabled.finish()

    def test_coverage_requires_all_three_observations(self):
        evidence = self.evidence()
        self.assertFalse(evidence.coverage(1, 0, 3))
        for visible, matched, code in [(1, 0, 3), (2, 1, 2), (1, 1, 1)]:
            request = ExportMetricsServiceRequest.FromString(metrics())
            signals = request.resource_metrics[0].scope_metrics[0].metrics
            for field, value in [("publishers.visible", visible), ("publishers.matched", matched),
                                 ("coverage", code)]:
                point = signals.add(name="ros2.topic." + field).gauge.data_points.add(as_int=value)
                point.attributes.add(key="ros2.topic").value.string_value = "/scan"
            evidence.consume("/v1/metrics", request.SerializeToString())
            self.assertTrue(evidence.coverage(visible, matched, code))
            self.assertFalse(evidence.coverage(visible, matched, 0))
            self.assertFalse(evidence.coverage(visible + 1, matched, code))
            self.assertFalse(evidence.coverage(visible, matched + 1, code))

    def test_rejects_wrong_records_and_duplicates_even_after_success(self):
        for bad in [logs(scope="other"), logs(logger="private"), logs(body="wrong"),
                    logs(level=9), logs(body="sentinel")]:
            with self.subTest(record=bad), self.assertRaises(AssertionError):
                self.evidence().consume("/v1/logs", bad)
        evidence = self.evidence()
        evidence.consume("/v1/logs", logs())
        with self.assertRaises(AssertionError):
            evidence.consume("/v1/logs", logs())
        with self.assertRaises(AssertionError):
            self.evidence(False).consume("/v1/logs", logs())
        with self.assertRaises(AssertionError):
            self.evidence().check_private(b"diagnostic sentinel")

    def test_missing_or_extraneous_signal_is_not_success(self):
        for bad in [metrics(topic="/other"), metrics(filtered=2), metrics(accepted=3),
                    metrics(receipts=0), metrics(receipts=2)]:
            with self.subTest(record=bad), self.assertRaises(AssertionError):
                evidence = self.evidence()
                evidence.consume("/v1/logs", logs())
                evidence.consume("/v1/metrics", bad)
                evidence.finish()
        with self.assertRaises(AssertionError):
            self.evidence().finish()


class InstalledProfilesTests(unittest.TestCase):
    def test_mixed_reliability_expectations_keep_dds_and_zenoh_distinct(self):
        from qualification.profile_live import coverage_sequence
        for rmw in ("rmw_fastrtps_cpp", "rmw_cyclonedds_cpp"):
            self.assertEqual(coverage_sequence(rmw), ((1, 0, 3), (2, 1, 2), (1, 1, 1)))
        self.assertEqual(coverage_sequence("rmw_zenoh_cpp"), ((1, 1, 1), (2, 2, 1), (1, 1, 1)))

    @staticmethod
    def batch(missing, writers):
        request = ExportMetricsServiceRequest.FromString(presence_metrics(observation(12, missing=missing)))
        signals = request.resource_metrics[0].scope_metrics[0].metrics
        for suffix, n in (("publishers.visible", writers), ("publishers.matched", writers),
                          ("coverage", 1 if writers else 3)):
            gauge = signals.add(name="ros2.topic." + suffix).gauge
            point = gauge.data_points.add(as_int=n, time_unix_nano=12_001_000_123)
            point.attributes.add(key="ros2.topic").value.string_value = "/plan"
        return request

    def test_plan_writers_must_change_with_the_node_in_one_complete_snapshot(self):
        for missing, writers in ((True, 0), (False, 1)):
            policy = ProfileEvidence("/robot", True, "/plan")
            evidence = Evidence("lab", "/scan", "nav", [], True, policy)
            evidence.consume("/v1/metrics", self.batch(missing, 1 - writers).SerializeToString())
            self.assertIsNone(policy.sample(0, missing))
            evidence.consume("/v1/metrics", self.batch(missing, writers).SerializeToString())
            self.assertEqual(policy.samples[12]["at"], 12.002)
            self.assertEqual(policy.samples[12]["plan_publishers"], writers)
            self.assertEqual(policy.samples[12]["state"], 4 if missing else 2)
            self.assertIsNotNone(policy.sample(0, missing))

    def test_silent_plan_cannot_supply_scan_receipt(self):
        policy = ProfileEvidence("/robot", True, "/plan")
        bad = self.batch(True, 0)
        for metric in bad.resource_metrics[0].scope_metrics[0].metrics:
            if metric.name == "ros2.topic.last_receipt":
                metric.gauge.data_points[0].attributes[0].value.string_value = "/plan"
        with self.assertRaisesRegex(AssertionError, "silent plan"):
            Evidence("lab", "/scan", "nav", [], True, policy).consume("/v1/metrics", bad.SerializeToString())

    def test_only_checked_batches_reach_the_collector(self):
        import threading
        from types import SimpleNamespace
        sent = []
        evidence = Evidence("lab", "/scan", "nav", ["sentinel"], True,
                            forward=lambda path, data: sent.append((path, data)))
        valid = ("/v1/metrics", metrics())
        receiver = SimpleNamespace(changed=threading.Condition(), signals=[valid])
        evidence.drain(receiver)
        evidence.drain(receiver)
        receiver.signals.append(("/v1/logs", logs(body="sentinel")))
        with self.assertRaises(AssertionError):
            evidence.drain(receiver)
        self.assertEqual(sent, [valid])
