#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Run in the native Noble maintainer container with the locked RoboStack runtime activated.
# CARGO_TARGET_DIR contains the native release agent. The compiler is maintainer-only.
set -euo pipefail
compiler=$(realpath "${1:?compiler prefix}")
output=$(realpath -m "${2:?archive output directory}")
root=$(cd "$(dirname "$0")/../../.." && pwd)
runtime=${CONDA_PREFIX:?activate the locked RoboStack runtime first}
source /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]]
cpu=$(uname -m)
case "$cpu" in
    aarch64) march=armv8-a ;;
    x86_64) march=x86-64 ;;
    *) echo "Unsupported Noble architecture: $cpu" >&2; exit 2 ;;
esac
export CC="$compiler/bin/$cpu-conda-linux-gnu-cc" CXX="$compiler/bin/$cpu-conda-linux-gnu-c++"
export CFLAGS="-march=$march -fPIC -O2 -isystem $runtime/include"
export CXXFLAGS="$CFLAGS"
export LDFLAGS="-L$runtime/lib -Wl,-rpath-link,$runtime/lib"
tools=$(mktemp -d)
trap 'rm -rf -- "$tools"' EXIT
ln -s /usr/bin/cmake "$tools/cmake"
export PATH="$tools:$runtime/bin:$compiler/bin:$PATH" CMAKE_GENERATOR=Ninja CMAKE_PREFIX_PATH="$runtime"
python "$root/verification/package.py" --native-target "$cpu-unknown-linux-gnu" --with-client-service-provider --output "$output"
python - "$output/roskva-linux-$cpu.zip" "$runtime" <<'PY'
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZipFile

with ZipFile(sys.argv[1]) as archive:
    expected = json.loads(archive.read("manifest.json"))["client_service_abi"]
runtime = Path(sys.argv[2])
for name in ("librcl.so", "librmw_implementation.so"):
    if expected[name] != hashlib.sha256((runtime / "lib" / name).read_bytes()).hexdigest():
        raise SystemExit(f"packaged ABI differs from the locked runtime for {name}")
PY
