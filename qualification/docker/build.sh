#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Maintainer container. /src is read-only. Only /artifacts is shared with CI.
set -eo pipefail
source /src/deployment/ros_container_limits.sh
source /opt/ros/lyrical/setup.bash
source /opt/witness/bin/activate
mkdir -p /build/stock /build/private
python /src/verification/package.py --stage-source --output /build/source
cd /build/source
for rmw in rmw_fastrtps_cpp rmw_cyclonedds_cpp rmw_zenoh_cpp; do
    RMW_IMPLEMENTATION="$rmw" python launch/roskva.py profile > "/tmp/$rmw.json"
    python - "$rmw" <<'PY'
import json, pathlib, sys
rmw = sys.argv[1]
profile = pathlib.Path('/tmp', rmw + '.json').read_bytes()
folder = pathlib.Path('launch/profiles')
if not any(json.loads(p.read_bytes()) == json.loads(profile) for p in folder.glob('*.json')):
    (folder / ('ci-' + rmw + '.json')).write_bytes(profile)
PY
done
CARGO_TARGET_DIR=/cargo python verification/package.py --native-target "$1" --with-client-service-provider --output /artifacts
cd /build/stock
sha256sum /opt/ros/lyrical/lib/librclcpp.so /opt/ros/lyrical/lib/rclcpp_components/component_container \
    > /artifacts/stock.sha256
colcon build --merge-install --install-base /opt/wheel --base-paths /src/native/wheel_components --cmake-args -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release
tar -C /opt -czf /artifacts/wheel.tar.gz wheel
sha256sum /opt/wheel/lib/libwheel_components.so >> /artifacts/stock.sha256
cd /build/private
version=$(python -c 'import xml.etree.ElementTree as E; print(E.parse("/opt/ros/lyrical/share/rclcpp/package.xml").findtext("version"))')
git clone --depth=1 --branch "$version" https://github.com/ros2/rclcpp upstream
python /src/adapters/rclcpp/prepare.py --version "$version" upstream src/rclcpp
colcon build --base-paths src --packages-select rclcpp --cmake-args -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release
cp -L install/rclcpp/lib/librclcpp.so /artifacts/librclcpp.so
