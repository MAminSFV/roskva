#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
runtime=/trial/project/.pixi/envs/default
export AMENT_PREFIX_PATH="/trial/work/wheel:$AMENT_PREFIX_PATH" PYTHONPATH="/witness:${PYTHONPATH:-}"
export PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python
out=/results
tests=/core/native/tests
provider=/trial/work/private/lib/librclcpp.so
args=(--agent /core/roskva-agent --stock-runtime "$runtime/lib/librclcpp.so")
python "$tests/qualify.py" "${args[@]}" --provider "$provider" --ordinary --output "$out/ordinary-before.json"
rc=0
reports=()
for executor in single-threaded multi-threaded; do
    for delivery in intra rmw; do
        report="$out/$executor-$delivery.json"
        reports+=("$report")
        export ROS_DOMAIN_ID=$((ROS_DOMAIN_ID+1))
        python "$tests/qualify.py" "${args[@]}" --provider "$provider" --glibc-preload \
            --executor "$executor" --delivery "$delivery" --output "$report" || rc=1
    done
done
if (( rc == 0 )); then
    python /core/native/package_profile.py --provider "$provider" --output "$out/companion.zip" \
        "${args[@]}" --schedule-evidence "$out/handler-timing" "${reports[@]}"
    python -m zipfile -e "$out/companion.zip" /tmp/installed
    ROSKVA_TIMER_DEADLINE_NS=10000000 python "$tests/qualify.py" "${args[@]}" --provider /tmp/installed/lib/librclcpp.so \
        --bundle /tmp/installed --output "$out/relocated.json" || rc=1
fi
python "$tests/qualify.py" "${args[@]}" --provider "$provider" --ordinary --output "$out/ordinary-after.json"
exit "$rc"
