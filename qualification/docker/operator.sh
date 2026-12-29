#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Called inside a disposable runtime container. No checkout or builder mounts.
set -eo pipefail
source /opt/ros/lyrical/setup.bash
source /opt/witness/bin/activate
for compiler in gcc g++ clang clang++ rustc colcon; do
    if command -v "$compiler"; then echo "Unexpected build tool: $compiler" >&2; exit 1; fi
done
cd /opt/product
archive=(/inputs/roskva-linux-*.zip)
[[ ${#archive[@]} == 1 ]]
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST ROS_DOMAIN_ID=62
if [[ $RMW_IMPLEMENTATION == rmw_zenoh_cpp ]]; then
    /opt/ros/lyrical/lib/rmw_zenoh_cpp/rmw_zenohd > "/results/router-$1.log" 2>&1 &
    router=$!
    trap 'kill "$router" 2>/dev/null || true' EXIT
fi
python -c 'import os; from rclpy.utilities import get_rmw_implementation_identifier as impl; assert impl() == os.environ["RMW_IMPLEMENTATION"]'
case "$1" in
    python)
        python verification/ros_userland_auto_profile.py --archive "${archive[0]}" --out /results/python \
            --scope-prefix dropin --execution native --control-rollback
        python verification/check_ros_userland.py /results/python --automatic-profile --out /results/python-audit.json
        timeout --kill-after=10s 75s python verification/docker/remap_smoke.py --out /results/remap
        ;;
    zenoh-driver)
        [[ $RMW_IMPLEMENTATION == rmw_zenoh_cpp ]]
        python verification/docker/zenoh_driver.py "$PWD" /results/zenoh-driver
        ;;
    cold)
        [[ $RMW_IMPLEMENTATION == rmw_cyclonedds_cpp ]]
        rc=0
        mkdir /results/cold-starts
        for attempt in {1..20}; do
            trial=/results/cold-starts/$attempt
            echo "Cold start $attempt/20"
            if ! python verification/security/discovered_services.py --client-provider --rmw "$RMW_IMPLEMENTATION" \
                --domain "$((149 + attempt))" --product-root "$PWD" --out "$trial"; then
                rc=1
            fi
            if [[ -f "$trial/result.json" ]]; then
                python verification/security/check_reader_receipt.py "$trial" --out "$trial/audit.json" || rc=1
            else
                rc=1
            fi
        done
        exit "$rc"
        ;;
    lgtm)
        python verification/lgtm/direct_callback.py --product-root "$PWD" --reference-archive "${archive[0]}" \
            --domain 122 --check-client-rtt --out /results/lgtm
        python verification/lgtm/alert_smoke.py --agent "$PWD/roskva-agent" > /results/alerts.log
        ;;
    qualify|cpp)
        tar -C /opt -xzf /inputs/wheel.tar.gz
        sha256sum -c /inputs/stock.sha256
        source /opt/wheel/local_setup.bash
        stock=/opt/ros/lyrical/lib/librclcpp.so
        if [[ $1 == qualify ]]; then
            reports=()
            for executor in single-threaded multi-threaded; do
                for delivery in intra rmw; do
                    report="/results/$executor-$delivery.json"
                    LD_LIBRARY_PATH="/maintainer:${LD_LIBRARY_PATH}" python native/tests/qualify.py \
                        --agent "$PWD/roskva-agent" --provider /maintainer/librclcpp.so --stock-runtime "$stock" \
                        --executor "$executor" --delivery "$delivery" --output "$report"
                    reports+=("$report")
                done
            done
            python native/package_profile.py --provider /maintainer/librclcpp.so --output /results/companion.zip \
                --agent "$PWD/roskva-agent" --stock-runtime "$stock" --schedule-evidence /results/handler-timing "${reports[@]}"
            (cd /results && sha256sum companion.zip > companion.sha256)
        else
            unzip -q /inputs/companion.zip -d /opt/companion
            common=(--agent "$PWD/roskva-agent" --provider /opt/companion/lib/librclcpp.so --stock-runtime "$stock")
            python native/tests/qualify.py "${common[@]}" --ordinary --output /results/cpp-before.json
            ROSKVA_TIMER_DEADLINE_NS=10000000 python native/tests/qualify.py "${common[@]}" \
                --bundle /opt/companion --output /results/cpp-traced.json
            python native/tests/qualify.py "${common[@]}" --ordinary --output /results/cpp-after.json
        fi
        ;;
    *) exit 2 ;;
esac
