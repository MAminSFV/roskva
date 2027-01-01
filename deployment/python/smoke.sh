#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Exercise a single wheel from outside the checkout in a sourced Lyrical shell.
set -euo pipefail
[[ $# == 1 ]] || { echo "Pass one native wheel" >&2; exit 2; }
wheel=$(realpath "$1")
versions=$(realpath "$(dirname "$0")/../versions.py")
profile_check=$(realpath "$(dirname "$0")/../../qualification/profile_abi.py")
version=$(python3 "$versions" cargo)
python_version=$(python3 "$versions" python)
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cd "$tmp"
python3 -m venv --system-site-packages --without-pip env
install_tool() {
    python3 -m pip --python "$tmp/env/bin/python" --disable-pip-version-check "$@"
}
install_tool install --no-index --no-deps --ignore-installed "$wheel"
cli="$tmp/env/bin/roskva"
env/bin/python - "$version" "$python_version" <<'PY'
import hashlib
from importlib.metadata import distribution
import json
from pathlib import Path
import sys
import sysconfig

root = Path(sysconfig.get_path("platlib")) / "roskva"
manifest = json.loads((root / "manifest.json").read_bytes())
wheel = distribution("roskva")
if wheel.metadata["License-Expression"] != "Apache-2.0":
    raise SystemExit("Missing wheel license expression")
for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.txt"):
    if name not in manifest["sha256"] or wheel.read_text("licenses/" + name) != (root / name).read_text():
        raise SystemExit(f"Missing or inconsistent license file: {name}")
if (manifest["version"], wheel.version) != tuple(sys.argv[1:]):
    raise SystemExit("Installed manifest or wheel differs from the requested release")
for name, expected in manifest["sha256"].items():
    if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
        raise SystemExit(f"Installed content differs for {name}")
PY
[[ "$("$cli" --version)" == "$version" ]]
env/bin/python -I -B "$profile_check" "$(env/bin/python -c 'import sysconfig; print(sysconfig.get_path("platlib"))')/roskva"
"$cli" guide > /dev/null
"$cli" doctor --strict --launch
"$cli" preview --seconds 1
"$cli" observe --help > /dev/null
"$cli" run --help > /dev/null
install_tool uninstall -y roskva
test ! -e "$cli"
test ! -e "$(env/bin/python -c 'import sysconfig; print(sysconfig.get_path("platlib"))')/roskva"
echo "PASS: wheel install, version, ROS diagnostics, preview, CLI and removal"
