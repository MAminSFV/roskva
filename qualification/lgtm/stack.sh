#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Run in a disposable, otherwise idle Linux guest with the exact core extracted.
set -euo pipefail
if [[ $# != 3 ]]; then
  echo "Usage: stack.sh up|snapshot|down PRODUCT_ROOT EVIDENCE_DIR" >&2
  exit 2
fi
action=$1
product=$(realpath "$2")
evidence=$(realpath -m "$3")
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
mkdir -p "$evidence"
compose=(sudo docker compose -p roskva-scoped-gate -f "$product/deployment/compose.yaml" -f "$here/pins.json")
case "$action" in
  up)
    if [[ -n "$("${compose[@]}" ps -aq)" ]]; then
      echo "The qualification project already has containers. Use a fresh project state." >&2
      exit 1
    fi
    "${compose[@]}" pull
    "${compose[@]}" up -d
    ;;
  snapshot)
    "${compose[@]}" ps --format json > "$evidence/containers.ndjson"
    "${compose[@]}" logs --no-color > "$evidence/stack.log"
    python3 - "$here/pins.json" "$product" "$evidence/stack.json" <<'PY'
import hashlib, json, pathlib, platform, subprocess, sys
pins, product, out = map(pathlib.Path, sys.argv[1:])
images = {}
for name, data in json.loads(pins.read_text())['services'].items():
    local, = json.loads(subprocess.check_output(['sudo','docker','image','inspect',data['image']]))
    assert data['image'] in local['RepoDigests']
    images[name] = {'pin':data['image'], **{k:local[k] for k in ['Id','Architecture','Os']}}
files = [p for p in (product/'deployment').rglob('*') if p.is_file() and '__pycache__' not in p.parts]
files.extend([product/'roskva-agent', product/'observer/core.py', product/'observer/__main__.py'])
out.write_text(json.dumps(dict(images=images,host=platform.platform(),system=platform.freedesktop_os_release(),
    docker=subprocess.check_output(['sudo','docker','version','--format','{{.Server.Version}}'],text=True).strip(),
    sha256={str(p.relative_to(product)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)}),indent=2)+'\n')
PY
    ;;
  down) "${compose[@]}" down ;;
  *) exit 2 ;;
esac
