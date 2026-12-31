#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
root=$PWD
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
python3 deployment/runtime.py --output "$work"
unzip -q "$work"/roskva-runtime-*.zip -d "$work/installed"
cd "$work/installed"
unset PYTHONPATH
./roskva --version
./roskva config validate "$root/docs/proposals/navigation.yaml"
python3 -I -B "$root/qualification/profile_abi.py" "$PWD"
./roskva observe --help >/dev/null
./roskva guide >/dev/null
python3 "$root/qualification/recovery_smoke.py" --agent ./roskva-agent
python3 "$root/qualification/export_smoke.py" --agent ./roskva-agent
