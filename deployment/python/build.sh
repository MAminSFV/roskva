#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Run from the project root with the pinned wheel tools on PATH.
set -euo pipefail
# auditwheel records the permissions of directories it creates during repair.
umask 022
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
# Keep archive timestamps stable across separate builds.
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-315532800}"
python -m hatchling build -t wheel -d "$tmp"
# The release builder uses Debian bookworm. Reject any need to patch the agent.
auditwheel repair --only-plat --patcher none --plat "manylinux_2_36_$(uname -m)" \
    --wheel-dir dist/python "$tmp"/*.whl
