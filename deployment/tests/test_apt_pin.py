# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise both installer modes without a real APT configuration or root privileges."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


INSTALLER = Path(__file__).resolve().parents[1] / "apt/install.sh"
PACKAGE = "ros-lyrical-roskva-agent"
KEY = "/etc/apt/keyrings/roskva-" + "a" * 64 + ".gpg"
SOURCE = "/etc/apt/sources.list.d/roskva.sources"
PREF = "/etc/apt/preferences.d/roskva.pref"

# No external commands are available. Capture installed configuration inside the fixture.
STUBS = r"""
function dpkg-query {
    if [[ "${!#}" == apt ]]; then echo "$APT_VERSION"; else echo "install ok installed $version"; fi
}
dpkg() {
    if [[ "$1" == --print-architecture ]]; then echo amd64; return; fi
    [[ "$*" == "--compare-versions 3.2.0 ge 3.1.0" ]]
}
function dpkg-deb {
    case "$3" in Package) echo "$package";; Version) echo "$version";; Architecture) echo "$arch";; esac
}
mktemp() { echo "$PWD"; }
chmod() { :; }
rm() { :; }
mkdir() { :; }
curl() { : > "$key"; }
sha256sum() { read -r line; }
function apt-get {
    if [[ "${!#}" == update ]]; then echo "$(<repo.sources)" > "$work/temporary"; fi
    [[ "$INSTALL" == ok || "$1" != install ]]
}
install() {
    if [[ "$1" == -d ]]; then return; fi
    local dest="${!#}" src="${@: -2:1}"
    echo "$dest" >> "$work/installed"
    echo "$(<"$src")" > "$work/${dest##*/}"
}
"""


class PinTests(unittest.TestCase):
    def invoke(self, *args, apt="3.2.0", install="ok"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        (self.work / "download").mkdir()
        script = INSTALLER.read_text().replace("((EUID == 0))", "true").replace(
            "source /etc/os-release", "ID=ubuntu VERSION_ID=26.04")
        return subprocess.run([shutil.which("bash"), "-c", STUBS + script, "install.sh",
                               "--repo", "https://host.invalid/project/apt", "--key-sha256", "a" * 64,
                               "--version", "1.2.3-rc.4", *args], cwd=self.work, text=True,
                              capture_output=True, env=dict(PATH="", APT_VERSION=apt, INSTALL=install))

    def test_persistent_allowlist_and_priority_precede_source_activation(self):
        result = self.invoke("--persist")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.work / "installed").read_text().splitlines(), [KEY, PREF, SOURCE])
        self.assertEqual((self.work / "roskva.pref").read_text(),
                         f"Package: {PACKAGE}\nPin: release o=Roskva,l=Roskva\nPin-Priority: 100\n")
        source = (self.work / "roskva.sources").read_text().splitlines()
        self.assertIn(f"Include: {PACKAGE}", source)
        self.assertIn(f"Signed-By: {KEY}", source)
        self.assertIn("Suites: rc", source)

    def test_ci_installs_without_persisting_pins_or_sources(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Include: {PACKAGE}", (self.work / "temporary").read_text().splitlines())
        self.assertFalse((self.work / "installed").exists())

    def test_unsupported_apt_or_install_failure_leaves_no_configuration(self):
        result = self.invoke("--persist", apt="3.0.0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Requires APT", result.stderr)
        self.assertFalse((self.work / "temporary").exists())
        result = self.invoke("--persist", install="failed")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.work / "installed").exists())
