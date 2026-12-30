# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Guard the pinned ROS image and admission of exact native source profiles."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from ruamel.yaml import YAML


ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / "adapters/rclcpp"


class NativeProfileTests(unittest.TestCase):
    def test_lyrical_and_dropin_use_the_release_image_and_keep_its_rclcpp(self):
        image = json.loads((ROOT / "deployment/release-images.json").read_text())["ros"]
        self.assertRegex(image, r"^ros:lyrical-ros-core@sha256:[0-9a-f]{64}$")
        jobs = YAML(typ="safe", pure=True).load(ROOT / ".github/workflows/verify.yml")["jobs"]
        self.assertEqual(jobs["lyrical-linux"]["container"], image)
        dockerfile = (ROOT / "qualification/docker/Dockerfile").read_text()
        self.assertIn(f"FROM {image} AS runtime", dockerfile)

        def install(job):
            script, = [step["run"] for step in jobs[job]["steps"] if "apt-get update" in step.get("run", "")]
            return script

        self.assertIn(image, install("lgtm"))
        for script in (install("lgtm"), install("lyrical-linux"), dockerfile):
            hold = "apt-mark hold ros-lyrical-rclcpp ros-lyrical-rclpy"
            self.assertLess(script.index(hold), script.index("apt-get install"))

    def test_both_builders_refuse_unknown_versions_and_missing_patches_before_clone(self):
        for script in ("native/ci-linux.sh", "qualification/docker/build.sh"):
            source = (ROOT / script).read_text()
            self.assertLess(source.index("adapters/rclcpp/stock_version.py"), source.index("git clone"))
        with tempfile.TemporaryDirectory() as tmp:
            adapter = Path(tmp) / "adapter"
            shutil.copytree(ADAPTER, adapter)
            manifest = Path(tmp) / "package.xml"

            def detect(version):
                manifest.write_text(f"<package><version>{version}</version></package>")
                return subprocess.run([sys.executable, "-B", adapter / "stock_version.py", manifest],
                                      cwd=tmp, text=True, capture_output=True)

            for version in ("32.0.3", "32.0.4"):
                detected = detect(version)
                self.assertEqual(detected.returncode, 0, detected.stderr)
                self.assertEqual(detected.stdout.strip(), version)
            unsupported = detect("32.0.7")
            self.assertNotEqual(unsupported.returncode, 0)
            self.assertIn("Unsupported native source profile", unsupported.stderr)
            (adapter / "loan-32.0.3.patch").unlink()
            self.assertNotEqual(detect("32.0.3").returncode, 0)
