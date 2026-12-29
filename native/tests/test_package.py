# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""A profile is issued only from the complete executor and delivery matrix."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launch_profile import digest
from package_profile import LINUX_COMPANION_FILES, package
from handler_timing import DEADLINE_NS, DISPATCH, KINDS, LIMITS, PERIOD_NS, check_schedule


def scheduled_handlers():
    lines, spans = [], []
    reset = 50_000_000
    epoch = 1_790_000_000_000_000_000
    for kind, (delivery, entity) in KINDS.items():
        timer = kind == "timer"
        rows = []
        for i in range(6):
            delay = 12_000_000 if i == 0 else 200_000
            start = reset + (i + 1) * PERIOD_NS + (delay if timer else 20_000_000)
            elapsed = 4_000_000 if timer else 7_000_000
            end = start + elapsed
            rows.append(f"{start},{epoch+start},{start},{end},{epoch+end},{end},1")
            span = {"name": DISPATCH, "ros2.boundary": DISPATCH, "ros2.kind": kind,
                    "ros2.runtime": "rclcpp", "ros2.process.instance": "42-trial",
                    "ros2.entity": entity, "ros2.entity.instance": kind,
                    "ros2.invocation": str(2*i + (1 if timer else 2)), "ros2.delivery": delivery,
                    "ros2.outcome": "unknown", "start": epoch + start, "end": epoch + end}
            if timer:
                span.update({"ros2.timer.start_delay_ns": delay,
                             "ros2.timer.release_to_finish_ns": delay + elapsed,
                             "ros2.timer.deadline_ns": DEADLINE_NS,
                             "ros2.timer.deadline_missed": i == 0})
            spans.append(span)
        lines.append(f"{kind} pid=42 dispatches=6 callables=6 steady_resolution_ns=1 system_resolution_ns=1 "
                     f"steady_read_p99_ns=10 anchor_read_p99_ns=20 reset_before_ns={reset-1} "
                     f"reset_after_ns={reset+1} boundary_rows=" + "|".join(rows))
    return "\n".join(lines), spans


class PackageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.library = self.root / 'librclcpp.so'
        self.library.write_bytes(b'qualified library')
        self.output = self.root / 'published' / 'bundle.zip'
        self.runtime = {"provider": digest(self.library), "stock": "stock", "container": "container",
                        "host": {"cpu": "trial"}, "rclcpp": "32.0.3", "rmw": "test_rmw",
                        "activation": "roskva-env-v1"}
        self.reports = []
        for executor in ('single-threaded', 'multi-threaded'):
            for delivery in ('intra', 'rmw'):
                report = self.root / f'{executor}-{delivery}.json'
                intra = 'true' if delivery == 'intra' else 'false'
                report.write_text(json.dumps({
                    'runtime_profile': self.runtime, 'executor': executor,
                    'delivery': delivery, 'witness': f'received=5 last=5 intra={intra} dispatches=6 timer_calls=1',
                    'spans': [{'name': 'ros2.executor.dispatch', 'ros2.delivery': delivery}] * 6,
                    'histogram_count': 6, 'outer_timing': {'verdict': 'pass'}, 'timer_sample': {'ros2.kind': 'timer'},
                    'service_sample': {'ros2.kind': 'service'}}))
                self.reports.append(report)

    def test_relocatable_archive(self):
        package(self.output, self.library, self.reports)
        with ZipFile(self.output) as archive:
            self.assertEqual(archive.read('lib/librclcpp.so'), self.library.read_bytes())
            for member in ('profile.json', 'launch_profile.py', 'LICENSE.rclcpp', 'NOTICE.rclcpp', 'LICENSE', 'NOTICE', 'README.md'):
                self.assertIn(member, archive.namelist())
            self.assertEqual(set(LINUX_COMPANION_FILES), {n for n in archive.namelist()
                             if n not in {"profile.json", "README.md"} and not n.startswith("evidence/")})
            self.assertEqual(sum(n.startswith('evidence/') for n in archive.namelist()), 4)
            profile = json.loads(archive.read("profile.json"))
            self.assertEqual(profile["runtime"]["activation"], "roskva-env-v1")
            self.assertNotIn("timer_deadline", profile["verified"])

    def test_issuance_requires_evidence_for_the_current_activation_contract(self):
        # A consistent matrix from a pre-rename provider must fail even if all timings pass.
        for activation in (None, "unknown-v2"):
            with self.subTest(activation=activation):
                for path in self.reports:
                    report = json.loads(path.read_text())
                    if activation is None:
                        del report["runtime_profile"]["activation"]
                    else:
                        report["runtime_profile"]["activation"] = activation
                    path.write_text(json.dumps(report))
                with self.assertRaisesRegex(ValueError, "activation"):
                    package(self.output, self.library, self.reports)
                self.assertFalse(self.output.exists())

    def test_deadline_profile_needs_both_executors_and_independent_schedule(self):
        limits = json.loads(LIMITS.read_text())
        witness, spans = scheduled_handlers()
        score = check_schedule(witness, spans, limits)
        self.assertEqual(score, {"checks": 6, "misses": 1, "max_error_ns": 3})
        hashes = {key: self.runtime[key] for key in ("container", "stock", "provider")}
        hashes.update(agent="agent", fixture="fixture")
        for executor in ("single-threaded", "multi-threaded"):
            for ordinary in (True, False):
                stem = ("stock-" if ordinary else "traced-") + executor
                path = self.root / (stem + ".json")
                manifest = self.root / (stem + ".manifest.json")
                trial = dict(self.runtime, executor=executor, hashes_before=hashes, ordinary=ordinary,
                             limits=limits, schedule_deadline_ns=DEADLINE_NS, runtime_profile=self.runtime)
                result = dict(verdict="pass", ordinary_launch=ordinary, executor=executor,
                              run_manifest=manifest.name, hashes_after=hashes, unchanged_hashes_verified=True,
                              mapped_files_verified=dict(container=True, fixture=True, stock=ordinary,
                                                         provider=not ordinary),
                              histogram_counts_by_kind={} if ordinary else {"timer": 6, "service": 6},
                              spans=[] if ordinary else spans, witness=witness, timer_schedule=score)
                manifest.write_text(json.dumps(trial))
                path.write_text(json.dumps(result))
            if executor == "single-threaded":
                with self.assertRaises(FileNotFoundError):
                    package(self.output, self.library, self.reports, self.root)
                self.assertFalse(self.output.exists())
        package(self.output, self.library, self.reports, self.root)
        with ZipFile(self.output) as archive:
            self.assertIs(json.loads(archive.read("profile.json"))["verified"]["timer_deadline"], True)
            self.assertEqual(set(LINUX_COMPANION_FILES), {n for n in archive.namelist()
                             if n not in {"profile.json", "README.md"} and not n.startswith("evidence/")})
            self.assertEqual(sum(n.startswith("evidence/handler-timing/") for n in archive.namelist()), 8)
        stock = self.root / "stock-single-threaded.json"
        original = stock.read_bytes()
        control = json.loads(original)
        control["witness"] = control["witness"].replace("timer ", "timer reset_clock_reads=0 ", 1)
        stock.write_text(json.dumps(control))
        with self.assertRaisesRegex(ValueError, "timer reset clock"):
            package(self.output, self.library, self.reports, self.root)
        control["witness"] = witness.replace(
            "reset_after_ns=50000001",
            "reset_after_ns=500000000 reset_clock_reads=1 reset_clock_before_ns=49999999 "
            "reset_clock_ns=50000000 reset_clock_after_ns=50000001", 1)
        stock.write_text(json.dumps(control))
        with self.assertRaisesRegex(ValueError, "overlaps timer"):
            package(self.output, self.library, self.reports, self.root)
        stock.write_bytes(original)
        # A coherent set of span fields can still conceal a pre-entry pause.
        spans[0].update({"ros2.timer.start_delay_ns": 0, "ros2.timer.release_to_finish_ns": 4_000_000,
                         "ros2.timer.deadline_missed": False})
        path.write_text(json.dumps(result))
        with self.assertRaisesRegex(ValueError, "independent release"):
            package(self.output, self.library, self.reports, self.root)
        trial["hashes_before"]["provider"] = "different"
        manifest.write_text(json.dumps(trial))
        with self.assertRaisesRegex(ValueError, "qualified runtime"):
            package(self.output, self.library, self.reports, self.root)

    def test_incomplete_evidence_or_changed_binary(self):
        with self.assertRaises(ValueError):
            package(self.output, self.library, self.reports[:-1])
        self.library.write_bytes(b'other build')
        with self.assertRaises(ValueError):
            package(self.output, self.library, self.reports)
        self.assertFalse(self.output.exists())

    def test_unsuccessful_timing_verdict_prevents_issuing_profile(self):
        path = self.reports[0]
        report = json.loads(path.read_text())
        for verdict in (None, "fail", "inconclusive"):
            with self.subTest(verdict=verdict):
                if verdict is None:
                    report.pop("outer_timing", None)
                else:
                    report["outer_timing"] = {"verdict": verdict}
                path.write_text(json.dumps(report))
                with self.assertRaisesRegex(ValueError, "outer dispatch timing"):
                    package(self.output, self.library, self.reports)
                self.assertFalse(self.output.exists())
