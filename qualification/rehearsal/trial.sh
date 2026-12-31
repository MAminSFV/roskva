#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Run inside one disposable Lyrical container. Never install into the host.
set -eo pipefail
test -f /.dockerenv
source /kit/deployment/ros_container_limits.sh
source /opt/ros/lyrical/setup.bash
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST PYTHONDONTWRITEBYTECODE=1
export NO_PROXY=127.0.0.1,grafana,collector
test "$ROS_DISTRO" = lyrical
test "$(dpkg --print-architecture)" = "$CPU"
root=/runtime
cli="$root/roskva"
tests=/kit/qualification
cd /tmp
phase=$1
mkdir -p /evidence
dpkg-query -W > /evidence/packages.tsv
# Nav2 uses the stock, unprofiled command and system Python.
if [[ $phase == nav2 ]]; then
    exec python3 "$tests/rehearsal/nav2.py" --roskva "$cli" --domain 91 --out /evidence/nav2.json
fi
source /opt/witness/bin/activate
if [[ $phase == install ]]; then
    dpkg -i /inputs/agent.deb
    test "$(dpkg-query -W -f='${Version}' ros-lyrical-roskva-agent)" = "$DEBIAN_VERSION"
    test "$(roskva --version)" = "$VERSION"
    diff -r /runtime /usr/lib/roskva
    test -s /usr/share/doc/ros-lyrical-roskva-agent/copyright
    for product in /runtime /usr/lib/roskva; do
        python -I "$tests/profile_abi.py" "$product"
        "$product/roskva" config validate /kit/docs/proposals/navigation.yaml
        "$product/roskva" doctor --strict --launch
    done
    python "$tests/profile_preview.py" --roskva /usr/bin/roskva --domain 62
    python "$tests/profile_live.py" --roskva /usr/bin/roskva --domain 63 --out /evidence/live.json
    dpkg -r ros-lyrical-roskva-agent
    test ! -e /usr/bin/roskva
    test ! -e /usr/bin/roskva-agent
    test ! -e /usr/lib/roskva
    exit 0
fi
if [[ $phase == security ]]; then
    domain=131
    for variant in literal wildcard default-deny; do
        python "$tests/security/access.py" --profile --product-root "$root" \
            --agent "$root/roskva-agent" --domain "$domain" --variant "$variant" --out "/evidence/$variant.json"
        domain=$((domain+1))
    done
    exit 0
fi

backend=(--grafana http://grafana:3000 --gateway http://collector:4318)
if [[ $phase == backend ]]; then
    python "$root/dashboard/check.py" --agent "$root/roskva-agent" "${backend[@]}" --out /evidence/smoke.json
    python "$tests/lgtm/profile_dashboard.py" --agent "$root/roskva-agent" "${backend[@]}" --out /evidence/replay.json
    exit 0
fi
test "$phase" = "$RMW_IMPLEMENTATION"
export ROS_DOMAIN_ID=64
if [[ $phase == rmw_zenoh_cpp ]]; then
    /opt/ros/lyrical/lib/rmw_zenoh_cpp/rmw_zenohd >/evidence/router.log 2>&1 &
    router=$!
    trap 'kill "$router" 2>/dev/null || true' EXIT
fi
python -c 'import os; from rclpy.utilities import get_rmw_implementation_identifier as rmw; assert rmw() == os.environ["RMW_IMPLEMENTATION"]'
trial=(--roskva "$cli" --domain "$ROS_DOMAIN_ID")
python "$tests/profile_preview.py" "${trial[@]}"
python "$tests/profile_live.py" "${trial[@]}" "${backend[@]}" --out /evidence/live.json
python "$tests/profile_load.py" "${trial[@]}" --out /evidence/load.json
if [[ $phase == rmw_zenoh_cpp ]]; then kill -0 "$router"; fi
