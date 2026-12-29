#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# The outer runner owns LGTM. Only the ROS workload and its Grafana client run in this container.
set -euo pipefail
: "${ROBOSTACK_PROJECT:?}" "${ROBOSTACK_PIXI:?}" "${TRIAL_DIR:?}" "${ROS_USERLAND_IMAGE:?}"
mkdir -p "$TRIAL_DIR/pixi-project/.pixi/envs/default" "$TRIAL_DIR/home"
cp "$ROBOSTACK_PROJECT"/{pixi.toml,pixi.lock} "$TRIAL_DIR/pixi-project/"
prefix="$ROBOSTACK_PROJECT/.pixi/envs/default"
exec sudo docker run --rm --pull never --platform "${ROS_USERLAND_PLATFORM:?}" --network host --read-only \
  --cap-drop ALL --security-opt no-new-privileges --user "$(id -u):$(id -g)" --tmpfs /tmp \
  -e HOME="$TRIAL_DIR/home" -e PYTHONDONTWRITEBYTECODE=1 -e RMW_IMPLEMENTATION=rmw_fastrtps_cpp \
  -e SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
  -v "$prefix/ssl/cacert.pem:/etc/ssl/certs/ca-certificates.crt:ro" \
  -v "$ROBOSTACK_PIXI:/probe/pixi:ro" -v "$TRIAL_DIR:$TRIAL_DIR" \
  -v "$TRIAL_DIR/pixi-project:/trial/project" -v "$prefix:/trial/project/.pixi/envs/default:ro" \
  -v "$TRIAL_DIR/product:$TRIAL_DIR/product:ro" -v "$TRIAL_DIR/core.zip:$TRIAL_DIR/core.zip:ro" \
  -v "$TRIAL_DIR/verification:$TRIAL_DIR/verification:ro" -w /trial/project "$ROS_USERLAND_IMAGE" \
  /probe/pixi run --no-config --as-is python "$@"
