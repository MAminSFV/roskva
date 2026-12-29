#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Keep system APT changes and the test CA inside a fresh, network-isolated container.
set -euo pipefail
repo=$(realpath "$1")
ros=$(python3 -c 'import json; print(json.load(open("deployment/release-images.json"))["ros"])')
docker run --rm --network none -v "$repo:/snapshot:ro" -v "$PWD/deployment/apt:/checks:ro" \
    "$ros" python3 -B /checks/smoke.py "$2" "$3"
