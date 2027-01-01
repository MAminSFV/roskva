# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check licensing at source and package boundaries without registry access."""
import hashlib
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from adapters.rclcpp.prepare import mark_changes
from deployment import inventory, runtime
from deployment.licenses import generate


ROOT = runtime.ROOT
OWNER = "M. Amin Safavi"
CONTACT = "39574137+MAminSFV@users.noreply.github.com"


class LicensingTests(unittest.TestCase):
    def test_package_identities(self):
        cargo = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]
        python = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        self.assertEqual(cargo["name"], "roskva")
        self.assertEqual(python["name"], cargo["name"])
        self.assertEqual(cargo["authors"], [OWNER])
        self.assertEqual(python["authors"], [{"name": OWNER}])
        self.assertEqual(python["maintainers"], [{"name": OWNER, "email": CONTACT}])
        self.assertEqual(python["urls"]["Repository"], cargo["repository"])
        self.assertEqual(cargo["license"], "Apache-2.0")
        self.assertEqual(python["license"], cargo["license"])
        self.assertIn("Copyright 2026 " + OWNER, (ROOT / "NOTICE").read_text())
        self.assertEqual((ROOT / "LICENSE").read_bytes(), (ROOT / "adapters/rclcpp/LICENSE.rclcpp").read_bytes())
        for path in ("native/wheel_components", "native/tests/nested_component", "native/tests/startup_fault_component"):
            doc = ElementTree.parse(ROOT / path / "package.xml")
            self.assertEqual(doc.findtext("license"), "Apache-2.0")
            self.assertEqual(doc.findtext("maintainer"), OWNER)
            self.assertEqual(doc.find("maintainer").get("email"), CONTACT)

    def test_project_sources_have_spdx_headers(self):
        for path in set(inventory.qualification_sources(ROOT).values()):
            if path.suffix in {".py", ".rs", ".c", ".cpp", ".hpp", ".sh", ".lean", ".bb", ".in"} or (
                    path.name in {"roskva", "justfile", "CMakeLists.txt", "Dockerfile", "layer.conf"}):
                lines = path.read_text().splitlines()[:3]
                self.assertIn("SPDX-License-Identifier: Apache-2.0", "\n".join(lines), path)
                self.assertIn("SPDX-FileCopyrightText:", "\n".join(lines), path)

    def test_notice_inventory_matches_the_lock_and_toolchain(self):
        lock = (ROOT / "Cargo.lock").read_bytes()
        notices = generate.OUTPUT.read_text()
        self.assertIn("Cargo.lock SHA-256 " + hashlib.sha256(lock).hexdigest(), notices)
        channel = tomllib.loads((ROOT / "rust-toolchain.toml").read_text())["toolchain"]["channel"]
        self.assertIn(f"Rust standard library {channel} (COPYRIGHT-library.html)", notices)
        index = notices.split("=" * 72, 1)[0]
        entries = [line.split(" | ")[0] for line in index.splitlines() if " | " in line]
        self.assertEqual(entries, [p["name"] + "-" + p["version"]
                                   for p in tomllib.loads(lock.decode())["package"] if "source" in p])
        for term in ("LICENSE-BoringSSL", "third_party/fiat/LICENSE", "LICENSE-UNICODE",
                     "src/spin/LICENSE", "Copyright notices for The Rust Standard Library"):
            self.assertIn(term, notices)

    def test_wrong_rust_library_report_cannot_be_relabelled(self):
        with self.assertRaisesRegex(ValueError, "COPYRIGHT-library.html"):
            generate.generate(Path("."), ROOT / "LICENSE")

    def test_license_fallback_requires_reviewed_version_and_expression(self):
        for key, expression in (("objc2-0.6.5", "MIT"), ("dispatch2-0.3.1", "Zlib OR Apache-2.0 OR MIT")):
            self.assertTrue(generate.reviewed_fallback(key, expression)[1].is_file())
            for changed in ((key + "1", expression), (key, "MIT OR Apache-2.0")):
                with self.assertRaisesRegex(ValueError, "review missing license"):
                    generate.reviewed_fallback(*changed)

    def test_notices_reject_tampered_crate(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = {"name": "sample", "version": "1", "checksum": "0" * 64}
            (Path(tmp) / "sample-1.crate").write_bytes(b"modified")
            with self.assertRaisesRegex(ValueError, "unexpected Cargo archive"):
                generate.crate_notices(package, Path(tmp))

    def test_debian_installs_copyright_and_maintainer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            agent = Path(tmp) / "roskva-agent"
            agent.write_bytes(b"fixture agent")
            agent.with_name("libroskva_profile.so").write_bytes(b"fixture profile")
            runtime.stage(root / "usr/lib/roskva", agent, {"system": "linux"})
            with patch("subprocess.check_output", return_value="arm64"), patch("subprocess.run"):
                runtime.debian(root, Path(tmp) / "test.deb", "arm64", 1700000000)
            self.assertIn(f"Maintainer: {OWNER} <{CONTACT}", (root / "DEBIAN/control").read_text())
            copyright_file = root / "usr/share/doc" / runtime.PACKAGE / "copyright"
            for name in inventory.LICENSE_FILES:
                self.assertIn((ROOT / name).read_bytes(), copyright_file.read_bytes())

    def test_rclcpp_overlay_marks_modifications_and_preserves_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp)
            (package / "src/rclcpp").mkdir(parents=True)
            paths = [package / "CMakeLists.txt", package / "src/rclcpp/executor.cpp"]
            for path in paths:
                path.write_bytes(b"original upstream attribution\n")
            mark_changes(package)
            for path in paths:
                header, body = path.read_bytes().split(b"\n", 1)
                self.assertIn(b"Modified by M. Amin Safavi", header)
                self.assertEqual(body, b"original upstream attribution\n")
            self.assertEqual((package / "NOTICE.rclcpp").read_bytes(),
                             (ROOT / "adapters/rclcpp/NOTICE.rclcpp").read_bytes())
