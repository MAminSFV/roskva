#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Maintainer-only Cyclone DDS control. Run after sourcing stock ROS, the stock-built
# wheel fixture and the protobuf test venv. The agent and provider ZIP are inputs.
set -eo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
agent=$(realpath "${1:?path to installed agent}")
archive=$(realpath "${2:?path to original private rclcpp archive}")
mkdir "${3:?new evidence directory}"
out=$(realpath "$3")
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST PYTHONDONTWRITEBYTECODE=1
first=${4:-205}
mkdir "$out/bundle"
python -m zipfile -e "$archive" "$out/bundle"
provider="$out/bundle/lib/librclcpp.so"
stock="$(ros2 pkg prefix rclcpp)/lib/librclcpp.so"
fixture=$(ros2 pkg prefix roskva_wheel_components)
sha256sum "$archive" "$agent" "$out/bundle/launch_profile.py" "$out/bundle/profile.json" \
    "$stock" "$provider" "$fixture"/lib/libwheel_components.so \
    "$root/native/tests/"{qualify.py,dispatch_timing.py,dispatch-timing-limits.json,evidence.py,workload_process.py} \
    "$root/native/launch_profile.py" "$0" > "$out/inputs.sha256"
args=(--agent "$agent" --stock-runtime "$stock" --provider "$provider")
runner="$root/native/tests/qualify.py"
export ROS_DOMAIN_ID=$first
rc=0
timeout 10 python "$out/bundle/launch_profile.py" run --strict -- --executor-type single-threaded \
    > "$out/packaged-profile.log" 2>&1 || rc=$?
echo "$rc" > "$out/packaged-profile.exit"
test "$rc" = 78
grep -q "selected RMW differs from evidence" "$out/packaged-profile.log"
failed=0
for executor in single-threaded multi-threaded; do
    for delivery in intra rmw; do
        export ROS_DOMAIN_ID=$((ROS_DOMAIN_ID + 1))
        name=$executor-$delivery
        rc=0
        # Explicit scoped activation for this qualification process and its descendants.
        # The installed launcher and its shipped profile remain unchanged.
        LD_LIBRARY_PATH="$out/bundle/lib:${LD_LIBRARY_PATH:-}" python "$runner" "${args[@]}" \
            --executor "$executor" --delivery "$delivery" --output "$out/$name.json" >"$out/$name.log" 2>&1 || rc=$?
        echo "$rc" > "$out/$name.exit"
        if ((rc)); then failed=1; fi
        echo "$name $rc"
    done
done
((failed == 0)) || exit 1

# Issue the temporary profile exclusively from four passing reports. Use a
# separate directory so the extracted original stays byte-identical.
mkdir "$out/experimental"
ln -s "$out/bundle/lib" "$out/experimental/lib"
# launch_profile.py anchors paths to its own resolved directory.
cp "$out/bundle/launch_profile.py" "$out/experimental/launch_profile.py"
python "$out/bundle/launch_profile.py" profile "$out/"{single,multi}-threaded-{intra,rmw}.json \
    > "$out/experimental/profile.json"
export ROS_DOMAIN_ID=$((ROS_DOMAIN_ID + 1))
python "$runner" "${args[@]}" --executor single-threaded --delivery rmw --bundle "$out/experimental" \
    --output "$out/experimental-launch.json" > "$out/experimental-launch.log" 2>&1
export ROS_DOMAIN_ID=$((ROS_DOMAIN_ID + 1))
python "$runner" "${args[@]}" --executor single-threaded --delivery rmw --ordinary \
    --output "$out/ordinary.json" > "$out/ordinary.log" 2>&1
sha256sum --check "$out/inputs.sha256" > "$out/post-run.txt"
