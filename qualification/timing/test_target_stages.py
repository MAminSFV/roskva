# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the V5 acquisition gates without starting ROS or a gateway."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

try:
    import google.protobuf
except ImportError:
    google = None
else:
    import target_campaign as campaign
    from gateway_usage import digest, save
    from target_score import MODES, REGIMES, score_campaign, validate_deployment

HERE = Path(__file__).resolve().parent


@unittest.skipIf(google is None, "requires protobuf")
class TargetStages(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.out = Path(temporary.name)
        self.plan = json.loads((HERE / "target-vm-control.json").read_bytes())
        self.limits = json.loads((HERE / "example-limits.json").read_bytes())
        save(self.out / "plan.json", self.plan)
        (self.out / "wheel-limits.json").write_bytes((HERE / "example-limits.json").read_bytes())
        self.gateway = {"listener": {"process_identity": {"boot_id": "boot"}},
                        "config_sha256": "config", "exe_sha256": "gateway"}
        save(self.out / "manifest.json", {
            "schema": 3, "host": {"machine": "aarch64"}, "boot_id": "boot",
            "plan_sha256": digest(self.out / "plan.json"), "limits_sha256": digest(HERE / "example-limits.json"),
            "gateway_kind": "test-owned debug Collector", "gateway_config_sha256": "config",
            "listener": self.gateway["listener"], "gateway_sha256": "gateway",
            "fixture_hashes": {name: digest(HERE / name) for name in ("callable_probe.py", "callable_audit.py")},
            "clean_controls": ["r01-ordinary"],
            "cases": [f"r01-{r}-{m}" for r in REGIMES for m in MODES],
        })

    def ordinary(self, args, plan, limits, directory):
        directory.mkdir()
        events, rows = [], []
        for i in range(1, limits["periods"] + 1):
            due = i * 10_000_000
            rows.append([due, due + 100, due + 250_100])
            events.extend([["entry", due, due, due + 1], ["return", due + 250_200, due, due + 250_201]])
        save(directory / "control.json", {"pid": 7, "exe_sha256": "python"})
        save(directory / "witness.json", {
            "period_ns": 10_000_000, "first_release_ns": 10_000_000, "anchor_error_ns": 1,
            "cpu_percent_one_core": 4, "peak_rss_bytes": 1024, "rmw": plan["rmw"],
            "ros_distro": "lyrical", "cpu": "aarch64", "python": "3.14", "rclpy": "10",
            "rows": rows, "outside_window_rows": [],
        })
        save(directory / "edges.json", {
            "pid": 7, "qualname": "main.<locals>.tick", "events": events,
            "ros_anchors_before": [[1, 2, 3]], "ros_anchors_after": [[due * 2] * 3],
        })

    def acquire(self):
        return campaign.run_stages(None, self.plan, self.limits, self.out, 1, "local", lambda: self.gateway)

    def test_schema_four_pins_all_timing_sources_before_baseline(self):
        path = self.out / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest.update(schema=4, fixture_hashes={f: digest(HERE / f) for f in campaign.FIXTURES})
        save(path, manifest)
        save(self.out / "gateway-after.json", self.gateway)
        self.ordinary(None, self.plan, self.limits, self.out / "r01-ordinary")
        self.assertEqual(score_campaign(self.out, through="ordinary")["baseline_status"], "ordinary_passed")
        for name in campaign.FIXTURES:
            with self.subTest(name=name):
                save(path, {**manifest, "fixture_hashes": {**manifest["fixture_hashes"], name: "wrong"}})
                with self.assertRaisesRegex(ValueError, "source differs"):
                    score_campaign(self.out, through="ordinary")

    def test_runtime_profiles_match_archive_before_and_after_trials(self):
        profiles = self.out / "launch/profiles"
        profiles.mkdir(parents=True)
        profile = profiles / "packaged.json"
        agent = self.out / "roskva-agent"
        agent.write_bytes(b"agent")
        save(profile, {"extension_sha256": "expected"})
        hashes = {p.relative_to(self.out).as_posix(): digest(p) for p in (profile, agent)}
        members = campaign.verified_members(self.out, {**hashes, "GETTING_STARTED.md": "unused"})
        self.assertEqual(members, hashes)
        extra = profiles / "generated.json"
        save(extra, {"extension_sha256": "different"})
        with self.assertRaisesRegex(ValueError, "profile set"):
            campaign.verified_members(self.out, members)
        extra.unlink()
        save(profile, {"extension_sha256": "different"})
        with self.assertRaisesRegex(ValueError, "packaged.json"):
            campaign.verified_members(self.out, members)
        profile.unlink()
        with self.assertRaisesRegex(ValueError, "profile set"):
            campaign.verified_members(self.out, members)

    def test_invalid_ordinary_stops_before_agent_and_replays(self):
        def wrong_pid(*args):
            self.ordinary(*args)
            save(args[-1] / "control.json", {"pid": 8, "exe_sha256": "python"})

        with patch.object(campaign, "clean_baseline", wrong_pid), patch.object(campaign, "target_case") as case:
            result = self.acquire()
            case.assert_not_called()
        self.assertEqual(result["baseline_status"], "ordinary_failed")
        self.assertEqual(len(result["unrun_cases"]), 12)
        self.assertEqual(result, score_campaign(self.out))

    def test_failed_off_stops_enabled_modes_and_replays(self):
        def fail(args, plan, limits, directory, mode, *rest):
            directory.mkdir()
            raise RuntimeError("acquisition failed")

        with patch.object(campaign, "clean_baseline", self.ordinary), patch.object(campaign, "target_case", fail):
            result = self.acquire()
        self.assertEqual(result["baseline_status"], "off_failed")
        self.assertEqual(result["qualification_verdict"], "fail")
        self.assertFalse(result["measurement_complete"])
        self.assertEqual(set(result["cases"]), {f"r01-{regime}-off" for regime in REGIMES})
        self.assertEqual(len(result["unrun_cases"]), 9)
        self.assertEqual(result, score_campaign(self.out))

    def test_all_repetitions_before_enabled_cases(self):
        self.plan["repetitions"] = 3
        order = []
        def record(args, plan, limits, directory, *rest):
            order.append(directory.name)

        def score(out, *, through):
            order.append(through)
            return {"baseline_status": "ordinary_passed" if through == "ordinary" else "pass"}

        with patch.object(campaign, "clean_baseline", record), patch.object(campaign, "target_case", record), \
                patch.object(campaign, "score_campaign", score):
            self.acquire()
        self.assertEqual(order[:4], ["r01-ordinary", "r02-ordinary", "r03-ordinary", "ordinary"])
        self.assertEqual(order[4:13], [f"r{i:02d}-{r}-off" for i in range(1, 4) for r in REGIMES])
        self.assertEqual(order[13], "off")
        self.assertEqual(len(set(order[14:-1])), 27)
        self.assertEqual(order[-1], "enabled")

    def test_arm_release_requires_physical_host_declaration(self):
        plan = {"classification": "representative-target", "budgets": {}}
        validate_deployment(plan, "x86_64")
        with self.assertRaisesRegex(ValueError, "physical host"):
            validate_deployment(plan, "aarch64")
        validate_deployment(dict(plan, physical_arm64_host=True), "arm64")
