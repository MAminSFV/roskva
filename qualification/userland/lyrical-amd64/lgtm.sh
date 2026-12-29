#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

export TRIAL_DIR="$RUNNER_TEMP/direct-lgtm"
export ROS_USERLAND_IMAGE="$IMAGE" ROS_USERLAND_PLATFORM=linux/amd64
export ROBOSTACK_PROJECT=/trial/project ROBOSTACK_PIXI="$RUNNER_TEMP/pixi"
export ROSKVA_TEST_CLIENT_RTT=1
# The trial is mounted separately, so stage real files including the shared image pins.
mkdir -p "$TRIAL_DIR/verification/lgtm"
cp -p qualification/lgtm/{run_direct.sh,robostack_python.sh,direct_callback.py,scoped_gate.py,client_rtt.py} \
    deployment/pins.json "$TRIAL_DIR/verification/lgtm/"
cp -a results/rollback/product "$TRIAL_DIR/product"
cp "$RUNNER_TEMP/archives/roskva-linux-x86_64.zip" "$TRIAL_DIR/core.zip"
receipts="$PWD/results/direct-lgtm"
cd "$TRIAL_DIR"
docker compose -f product/deployment/compose.yaml -f verification/lgtm/pins.json pull
trap 'if [[ -d direct ]]; then cp -a direct "$receipts"; fi' EXIT
bash verification/lgtm/run_direct.sh product core.zip direct 198 "$TRIAL_DIR/verification/lgtm/robostack_python.sh"
