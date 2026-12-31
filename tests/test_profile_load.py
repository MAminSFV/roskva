# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Portable controls for the M5 live workload witness. No middleware claims."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import signal
import tempfile
from threading import Condition
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

from qualification import profile_load as load


class SamplingTests(unittest.TestCase):
    def test_observer_must_confirm_witness_middleware_and_settings(self):
        config = dict(event="observer_config", rmw="rmw_zenoh_cpp", domain_id=8, rosout=False,
                      topic_qos="reliable", interval_s=0.25)
        line = json.dumps(config).encode()
        load.check_config(b"starting\n" + line, 8, "rmw_zenoh_cpp")
        for bad in (b"", line + b"\n" + line, line.replace(b"8", b"9"), line.replace(b"false", b"true"),
                    line.replace(b"rmw_zenoh_cpp", b"rmw_cyclonedds_cpp"), line.replace(b"0.25", b"0.75")):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                load.check_config(bad, 8, "rmw_zenoh_cpp")

    @patch.object(os, "killpg", create=True)
    @patch.object(signal, "SIGKILL", 9, create=True)
    def test_shutdown_sweeps_orphaned_children(self, killpg):
        process = Mock(pid=27)
        process.poll.return_value = None
        killpg.side_effect = ProcessLookupError()
        load.shutdown(process)
        process.send_signal.assert_called_once_with(signal.SIGINT)
        process.wait.assert_called_once_with(timeout=20)
        process.poll.return_value = 1
        killpg.side_effect = None
        with self.assertRaisesRegex(AssertionError, "children"):
            load.shutdown(process)
        killpg.assert_called_with(27, signal.SIGKILL)

    def test_failed_trials_record_only_failure_class_and_never_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "evidence.json"
            args = ["load", "--out", str(output), "--domain", "11", "--roskva", "test"]
            with patch("sys.argv", args), patch.object(load, "run", side_effect=ValueError("private")) as trial:
                with self.assertRaises(ValueError):
                    load.main()
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    load.main()
                trial.assert_called_once()
            self.assertEqual(json.loads(output.read_text()), {"domain": 11, "error": "ValueError"})

    def test_pid_binding_needs_both_unique_direct_children(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            parent = proc / "7/task/7"
            parent.mkdir(parents=True)
            for pid, cmd in {"10": b"/opt/bin/roskva-agent\0serve\0",
                             "11": b"/usr/bin/python3\0-m\0observer\0--no-logs\0",
                             "12": b"roskva-agent\0status\0"}.items():
                (proc / pid).mkdir()
                (proc / pid / "cmdline").write_bytes(cmd)
            children = parent / "children"
            children.write_text("11 10 ")
            self.assertEqual(load.collector_pids(7, proc), dict(agent=10, observer=11))
            for invalid in ("", "11", "10 10 11", "10 12", "10 11 12"):
                children.write_text(invalid)
                with self.subTest(invalid=invalid), self.assertRaises(AssertionError):
                    load.collector_pids(7, proc)

    def test_sum_simultaneous_rss_and_use_only_received_body_lengths(self):
        batches = [("/v1/metrics", b"abc"), ("/v1/metrics", b"de")]
        result = load.measurement([(9, 2), (1, 11)], batches, 100, 4, 4)
        self.assertEqual(result, dict(peak_rss_bytes=12, observer_peak_rss_bytes=11, agent_peak_rss_bytes=9,
                                      otlp_bytes=5, metric_batches=2, elapsed_ns=100, samples=2,
                                      published=4, received=4))

    def test_unusable_windows_do_not_become_measurements(self):
        good = dict(samples=[(1, 2)], batches=[("/v1/metrics", b"ok")] * 2, elapsed=100,
                    published=4, received=4)
        for bad in (dict(samples=[]), dict(samples=[(2, 0)]), dict(elapsed=0), dict(published=0, received=0),
                    dict(received=3), dict(received=5), dict(batches=[("/v1/metrics", b"ok")]),
                    dict(batches=[("/v1/logs", b"ok")] * 2), dict(batches=[("/v1/metrics", b"")] * 2)):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                load.measurement(**{**good, **bad})


def batch(topic, receipts, profiled):
    request = ExportMetricsServiceRequest()
    resource = request.resource_metrics.add()
    resource.resource.attributes.add(key="ros2.scope").value.string_value = "fixture"
    metrics = resource.scope_metrics.add().metrics
    for suffix in ("coverage", "publishers.visible", "publishers.matched"):
        row = metrics.add(name="ros2.topic." + suffix).gauge.data_points.add(as_int=1)
        row.attributes.add(key="ros2.topic").value.string_value = topic
    row = metrics.add(name=load.RECEIPTS).sum.data_points.add(as_int=receipts)
    row.attributes.add(key="ros2.topic").value.string_value = topic
    if profiled:
        row = metrics.add(name="ros2.collection.events").sum.data_points.add(as_int=1)
        row.attributes.add(key="reason").value.string_value = "profile_available"
    return "/v1/metrics", request.SerializeToString()


class Graph:
    def __init__(self, profiled):
        self.profiled = profiled
        self.readers = {}
        self.receipts = self.excluded = 0
        self.receiver = SimpleNamespace(changed=Condition(), signals=[])

    def create_publisher(self, kind, topic, depth):
        selected = topic.endswith("/robot1/scan")
        self.readers[topic] = int(selected)

        def publish(message):
            if selected:
                self.receipts += 1
                self.receiver.signals.append(batch(topic, self.receipts, self.profiled))
            elif len(message.data) == 65536:
                self.excluded += 1

        if selected:
            self.receiver.signals.append(batch(topic, self.receipts, self.profiled))
        return SimpleNamespace(topic=topic, publish=publish, get_subscription_count=lambda: self.readers[topic])

    def destroy_publisher(self, writer):
        self.readers[writer.topic] = 0
        return True

    def get_subscriptions_info_by_topic(self, topic):
        return [object()] * self.readers.get(topic, 0)


class WorkloadTests(unittest.TestCase):
    def trial(self, profiled):
        graph = Graph(profiled)
        trial = load.Trial(graph, SimpleNamespace, "fixture", graph.receiver)
        trial.process = SimpleNamespace(pid=5, poll=lambda: None)
        return trial

    @patch.object(load, "PERIOD_NS", 0)
    @patch.object(load, "process_reading", side_effect=lambda pid: (0, 100 * pid))
    @patch.object(load, "collector_pids", return_value={"agent": 20, "observer": 12})
    def test_comparison_excludes_warmup_and_rebinds(self, *_):
        for profiled in (False, True):
            with self.subTest(profiled=profiled):
                trial = self.trial(profiled)
                with trial.writer() as writer:
                    result = trial.workload(writer, profiled)
                self.assertEqual(result["published"], 80)
                self.assertEqual(result["received"], 80)
                self.assertEqual(result["samples"], 80)
                self.assertEqual(result["peak_rss_bytes"], 3200)
                self.assertEqual(result["metric_batches"], 80)
                self.assertEqual(trial.node.excluded, 81)
                if profiled:
                    self.assertEqual(trial.churn(), dict(cycles=3, attachments=3, detachments=3, received=3,
                                                         excluded_readers=0))
                    self.assertEqual(trial.received, 84)
                self.assertEqual(result["otlp_bytes"],
                                 sum(len(body) for _, body in trial.receiver.signals[2:82]))

    def test_profile_witness_rejects_explicit_only(self):
        trial = self.trial(False)
        with trial.writer() as writer, self.assertRaisesRegex(AssertionError, "observation mode"):
            trial.workload(writer, True)

    def test_duplicate_and_excluded_readers_abort(self):
        for forbidden in (True, False):
            trial = self.trial(True)
            trial.node.readers[trial.excluded if forbidden else trial.topic] = 1 if forbidden else 2
            with self.assertRaises(AssertionError):
                trial.poll()

    def test_lingering_reader_after_removal_fails_closed(self):
        trial = self.trial(True)
        trial.node.readers[trial.topic] = 1
        with patch.object(load.time, "monotonic", side_effect=[0, 16]), self.assertRaisesRegex(
                TimeoutError, "retirement"):
            trial.churn()

    def test_payload_or_duplicate_receipt_aborts(self):
        for duplicate in (False, True):
            trial = self.trial(True)
            trial.receiver.signals.append(batch(trial.topic, 1, True) if duplicate else
                                          ("/v1/metrics", trial.message.data.encode()))
            with self.assertRaises(AssertionError):
                trial.poll()
