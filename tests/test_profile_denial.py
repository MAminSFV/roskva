# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Independent controls for the installed SROS2 profile denial trial."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

from qualification.security import access


ROOT = Path(__file__).resolve().parents[1]
DIAGNOSTICS = b"""{"event":"observer_security","reader_prefilter":"verified_reader_denials"}
roskva observer topic: topic_policy_denied
{"event":"profile_admission","selected":2,"deferred":0}
{"event":"observer_config","domain_id":131,"rmw":"rmw_fastrtps_cpp","rosout":false}
"""
CANARIES = {"public": "public-canary", "private": "private-canary"}


def packet(public=31, private=None, denied=1, fresh=1, available=1, logs=0, scope="trial"):
    request = ExportMetricsServiceRequest()
    resource = request.resource_metrics.add()
    resource.resource.attributes.add(key="ros2.scope").value.string_value = scope
    metrics = resource.scope_metrics.add().metrics
    readings = metrics.add(name="ros2.topic.observed.messages").sum.data_points
    for topic, count in [(access.PUBLIC, public), (access.PRIVATE, private)]:
        if count is not None:
            readings.add(as_int=count).attributes.add(key="ros2.topic").value.string_value = topic
    if denied is not None:
        event = metrics.add(name="ros2.collection.events").sum.data_points.add(as_int=denied)
        event.attributes.add(key="reason").value.string_value = "topic_policy_denied"
    for name, value in (("fresh", fresh), ("graph_available", available), ("logs_enabled", logs)):
        metrics.add(name="ros2.observer." + name).gauge.data_points.add(as_int=value)
    return "/v1/metrics", request.SerializeToString()


def score(*packets, diagnostics=DIAGNOSTICS):
    return access.profile_evidence(packets, diagnostics, "trial", 131)


class ReaderDenialTests(unittest.TestCase):
    def test_actual_rust_selector_requests_both_names_before_discovery(self):
        product = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")).resolve() / "debug"
        agent = product / "roskva-agent"
        with TemporaryDirectory() as temp:
            work = Path(temp)
            command = access.profile_command(product, agent, work)
            self.assertEqual(command[:3], [product / "roskva", "observe", "--config"])
            self.assertNotIn("--topic", command)
            data = dict(yaml=command[3].read_text(), graph=dict(nodes=[], topics={}))
            plan = json.loads(subprocess.check_output([agent, "profile", "preview"],
                                                      input=json.dumps(data), text=True, timeout=10))
            self.assertEqual(plan["topics"], {access.PUBLIC: [], access.PRIVATE: []})
            self.assertFalse(plan["logs"]["enabled"])
            with self.assertRaises(ValueError):
                access.profile_command(product, work / "other-agent", work)

    def test_complete_export_and_independent_readers_are_required(self):
        result = score(packet(public=1), packet(), packet())
        self.assertEqual(result["profile_policy_denied"], 1)
        self.assertTrue(access.profile_passed(result, [2, 1]))
        for matches in ([2, 0], [1, 1], [2, 2], [3, 1]):
            self.assertFalse(access.profile_passed(result, matches))
        for signals in ([], [packet(public=1), packet(fresh=0)], [packet(available=0)],
                        [packet(denied=None)], [packet(denied=0)], [packet(denied=2)],
                        [packet(), packet(denied=2)], [packet(logs=1)]):
            self.assertFalse(access.profile_passed(score(*signals), [2, 1]))

    def test_control_must_use_a_verified_policy_and_emit_one_name_free_denial(self):
        for old, new in ((b"verified_reader_denials", b"unavailable"),
                         (b"topic_policy_denied", b"topic_type_unavailable"),
                         (b"topic:", b"topic /access/private:"), (b"false", b"true"),
                         (b"131", b"132"), (b"fastrtps", b"cyclonedds"),
                         (b'"selected":2', b'"selected":1'), (b'"deferred":0', b'"deferred":1')):
            with self.subTest(field=old):
                result = score(packet(), diagnostics=DIAGNOSTICS.replace(old, new))
                self.assertFalse(access.profile_passed(result, [2, 1]))

    def test_all_exports_must_belong_to_this_run(self):
        for extra in (packet(scope="other"), ("/v1/logs", b""), ("/v1/traces", b"")):
            with self.assertRaises(RuntimeError):
                score(packet(), extra)

    def test_delivery_requires_exact_positive_and_negative_controls_even_on_final_flush(self):
        def delivered(signals, witness=None, console=b""):
            passed, _ = access.delivery_evidence(signals, DIAGNOSTICS + console, CANARIES,
                                                 [30, 30] if witness is None else witness)
            return passed

        self.assertTrue(delivered([packet(public=1), packet()]))
        for signals in ([packet(public=30)], [packet(public=32)], [packet(), packet(private=0)],
                        [packet(private=1), packet()], [packet(), ("/v1/logs", b"private-canary")]):
            self.assertFalse(delivered(signals))
        for witness in ([30, 29], [29, 30], [31, 30]):
            self.assertFalse(delivered([packet()], witness=witness))
        for marker in (access.PRIVATE, *CANARIES.values()):
            self.assertFalse(delivered([packet()], console=marker.encode()))
