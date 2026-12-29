# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Cross-robot duration swaps that preserve the global distribution and each robot's count."""
from bisect import bisect_left
import hashlib
from io import BytesIO
from zipfile import ZipFile
from pathlib import Path
import sys
import tempfile
import unittest

VERIFY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(VERIFY))
from check_signal_trial import check_inputs, check_robot_histograms, packets, scopes


def robot_control():
    """Two synthetic clients use the same service name, GID and sequence numbers."""
    request = scopes.ExportMetricsServiceRequest()
    intervals = {}
    # Keep the OTLP sums and buckets independent of the request/response witness.
    # Index 0 is warmup. Index 1 shares a bucket and index 2 straddles 1 ms.
    for tag, durations_us, counts, total in (
        ("alpha", [14000, 2300, 900], [1, 1, 0, 1, 0], 0.0172),
        ("beta", [17000, 2600, 1100, 600], [1, 2, 0, 1, 0], 0.0213),
    ):
        events = []
        for seq, duration in enumerate(durations_us, 1):
            start = seq * 100_000_000
            events.extend([dict(gid="client", sequence=seq, phase="request", stamp_ns=start),
                           dict(gid="client", sequence=seq, phase="response", stamp_ns=start + duration * 1000)])
        intervals[tag] = [(end - start) / 1e9 for _, start, end in scopes.expected_spans(events)]

        resource = request.resource_metrics.add()
        for key, value in (("robot.id", tag), ("ros2.scope", "domain-" + tag), ("service.instance.id", "agent-" + tag)):
            resource.resource.attributes.add(key=key).value.string_value = value
        metric = resource.scope_metrics.add().metrics.add(name="ros2.service.round_trip.duration", unit="s")
        metric.histogram.aggregation_temporality = 2
        point = metric.histogram.data_points.add(count=sum(counts), sum=total, bucket_counts=counts,
                                                 explicit_bounds=[0.001, 0.005, 0.01, 0.05])
        point.attributes.add(key="ros2.service").value.string_value = "/robot/add"
    return [("/v1/metrics", request.SerializeToString())], intervals


class CrossRobotHistograms(unittest.TestCase):
    def setUp(self):
        signals, self.intervals = robot_control()
        with tempfile.TemporaryDirectory() as folder:
            scopes.save_packets(Path(folder), signals)
            self.signals = packets(Path(folder))
        self.assertEqual(check_robot_histograms(self.signals, self.intervals), {"alpha": 1, "beta": 1})

    def swapped(self, alpha, beta):
        signals = []
        for route, data in self.signals:
            if route == "/v1/metrics":
                request = scopes.ExportMetricsServiceRequest.FromString(data)
                for res in request.resource_metrics:
                    tag = scopes.labels(res.resource.attributes)["robot.id"]
                    prior, other = (alpha, beta) if tag == "alpha" else (beta, alpha)
                    for scope in res.scope_metrics:
                        for metric in scope.metrics:
                            if metric.name != "ros2.service.round_trip.duration":
                                continue
                            for point in metric.histogram.data_points:
                                if point.count == len(self.intervals[tag]):
                                    point.bucket_counts[bisect_left(point.explicit_bounds, prior)] -= 1
                                    point.bucket_counts[bisect_left(point.explicit_bounds, other)] += 1
                                    point.sum += other - prior
                data = request.SerializeToString()
            signals.append((route, data))
        # The original scope checks only consume histogram counts for this metric.
        self.assertEqual(scopes.summarize(signals), scopes.summarize(self.signals))
        return signals

    def test_durations_cross_a_bucket_boundary(self):
        signals = self.swapped(self.intervals["alpha"][2], self.intervals["beta"][2])
        with self.assertRaisesRegex(AssertionError, "service buckets disagree"):
            check_robot_histograms(signals, self.intervals)

    def test_durations_in_the_same_bucket(self):
        signals = self.swapped(self.intervals["alpha"][1], self.intervals["beta"][1])
        with self.assertRaisesRegex(AssertionError, "service sum disagrees"):
            check_robot_histograms(signals, self.intervals)


class InstalledAdapters(unittest.TestCase):
    def test_signal_replay_binds_archived_agent_and_wire_as_a_pair(self):
        files = ("ros2-otel-agent", "shared_io/ros2_otel_wire.py", "observer/__main__.py", "observer/core.py")
        hashes = {Path(name).name: hashlib.sha256(name.encode()).hexdigest() for name in files}
        manifest = {"artifacts_sha256": hashes}
        with ZipFile(BytesIO(), "w") as package:
            for name in files:
                package.writestr(name, name.encode())
            check_inputs(manifest, package)
            with self.assertRaisesRegex(ValueError, "artifact"):
                check_inputs({"artifacts_sha256": {**hashes, files[0]: "0" * 64}}, package)
            package.writestr("roskva-agent", b"unrelated")
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                check_inputs(manifest, package)

    def test_signal_audit_requires_moved_sources_and_accepts_legacy_packages(self):
        old = ("roskva-agent", "observer/__main__.py", "observer/core.py", "shared_io/roskva_wire.py")
        digest = hashlib.sha256(b"original").hexdigest()
        manifest = {"artifacts_sha256": {Path(name).name: digest for name in old}}
        with ZipFile(BytesIO(), "w") as package:
            for name in old:
                package.writestr(name, b"original")
            check_inputs(manifest, package)
            adapter = "adapters/observer/core.py"
            package.writestr(adapter, b"original")
            with self.assertRaisesRegex(ValueError, "adapters"):
                check_inputs(manifest, package)
            manifest["adapter_sha256"] = {adapter: digest}
            check_inputs(manifest, package)
            manifest["adapter_sha256"][adapter] = "0" * 64
            with self.assertRaisesRegex(ValueError, "adapters"):
                check_inputs(manifest, package)


if __name__ == "__main__":
    unittest.main()
