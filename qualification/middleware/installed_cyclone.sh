#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Run both sealed archives from new paths. Inputs: core ZIP, companion ZIP,
# new output directory, first free domain. Activate stock ROS and the test venv.
set -eo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
core=$(realpath "${1:?core ZIP}")
overlay=$(realpath "${2:?Cyclone companion ZIP}")
mkdir "${3:?new output directory}"
out=$(realpath "$3")
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST PYTHONDONTWRITEBYTECODE=1
export ROS_DOMAIN_ID=${4:-205}
stock="$(ros2 pkg prefix rclcpp)/lib/librclcpp.so"
bundle="$out/initial"
mkdir "$bundle" "$out/core" "$out/receipts"
python -m zipfile -e "$core" "$out/core"
python -m zipfile -e "$overlay" "$bundle"
agent="$out/core/roskva-agent"
chmod +x "$agent"
sha256sum "$core" "$overlay" "$stock" "$agent" "$0" > "$out/receipts/inputs.sha256"
python - "$out/core" "$overlay" "$bundle" > "$out/receipts/extracted.json" <<'PY'
import hashlib,json,sys
from pathlib import Path
from zipfile import ZipFile

core, archive, bundle = map(Path, sys.argv[1:])
digest = lambda b: hashlib.sha256(b).hexdigest()
manifest = json.loads((core / "manifest.json").read_bytes())
assert all(digest((core / f).read_bytes()) == h for f, h in manifest["sha256"].items())
with ZipFile(archive) as z:
    files = {f: digest(z.read(f)) for f in z.namelist()}
assert all(digest((bundle / f).read_bytes()) == h for f, h in files.items())
print(json.dumps({"core_members_verified":len(manifest["sha256"]), "companion_members_verified":files}, indent=2))
PY
receipts="$out/receipts"
mkdir "$receipts/handlers"
failed=0
run_case() {
    local label=$1
    shift
    local rc=0
    "$@" > "$receipts/$label.log" 2>&1 || rc=$?
    echo "$rc" > "$receipts/$label.exit"
    if ((rc)); then failed=1; fi
    echo "$label $rc"
    export ROS_DOMAIN_ID=$((ROS_DOMAIN_ID + 1))
}
for executor in single-threaded multi-threaded; do
    for delivery in intra rmw; do
        name=$executor-$delivery
        run_case "$name" python "$root/native/tests/qualify.py" --agent "$agent" --stock-runtime "$stock" \
            --provider "$bundle/lib/librclcpp.so" --bundle "$bundle" --executor "$executor" --delivery "$delivery" \
            --output "$receipts/$name.json"
        if [[ "$name" == "single-threaded-intra" ]]; then
            mv "$bundle" "$out/relocated companion"
            bundle="$out/relocated companion"
        fi
    done
done
run_case rollback python "$root/native/tests/qualify.py" --agent "$agent" --stock-runtime "$stock" \
    --provider "$bundle/lib/librclcpp.so" --ordinary --delivery rmw --output "$receipts/rollback.json"
for mode in stock traced; do
    args=(--ordinary)
    if [[ "$mode" == traced ]]; then args=(--bundle "$bundle"); fi
    for executor in single-threaded multi-threaded; do
        label=handlers/$mode-$executor
        run_case "$label" python "$root/native/tests/qualify_handlers.py" --agent "$agent" --stock-runtime "$stock" \
            --provider "$bundle/lib/librclcpp.so" "${args[@]}" --executor "$executor" --scope "cyclone-$mode-$executor" \
            --output "$receipts/$label.json" --wire-output "$receipts/$label.ndjson"
    done
done
sha256sum --check "$receipts/inputs.sha256" > "$receipts/post-run.txt"
exit "$failed"
