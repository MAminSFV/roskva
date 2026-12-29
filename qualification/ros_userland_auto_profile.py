# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the packaged default callback selector and compare direct vs traced wheel shutdowns."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
import traceback
from zipfile import ZipFile

from ros_userland import capture, exercise_callbacks, matches_target, save, sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--scope-prefix', default='amd64')
    parser.add_argument('--execution', choices=['native', 'emulated'], default='emulated')
    parser.add_argument('--control-rollback', action='store_true',
                        help='exercise ordinary, automatic and ordinary again with bracketed OTLP controls')
    args = parser.parse_args()
    if not re.fullmatch('[a-z][a-z0-9-]{0,30}', args.scope_prefix):
        parser.error('invalid scope prefix')
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    root = out/'product'
    with ZipFile(args.archive) as archive:
        archive.extractall(root)
        manifest = json.loads(archive.read('manifest.json'))
        assert len(archive.namelist()) == len(manifest['sha256']) + 1
        assert set(archive.namelist()) == set(manifest['sha256']) | {'manifest.json'}
    assert matches_target(manifest)
    member_hashes = {name: sha(root/name) for name in manifest['sha256']}
    assert member_hashes == manifest['sha256']
    (root/'roskva-agent').chmod(0o755)
    fingerprint = json.loads(subprocess.check_output([sys.executable, str(root/'launch/roskva.py'), 'profile']))
    matching = [p for p in (root/'launch/profiles').glob('*.json') if json.loads(p.read_bytes()) == fingerprint]
    assert len(matching) == 1
    cases = [(mode + '-' + s.name.lower(), mode, s) for s in (signal.SIGINT, signal.SIGTERM)
             for mode in ('stock', 'automatic')]
    if args.control_rollback:
        cases = [('ordinary-before', 'stock', signal.SIGINT), ('automatic-strict', 'automatic', signal.SIGINT),
                 ('ordinary-after', 'stock', signal.SIGINT)]
    save(out/'plan.json', {'launch_cases':[{'case':name,'mode':mode,'signal':s.name} for name,mode,s in cases],
         'arch':platform.machine(),'execution':args.execution,'scope_prefix':args.scope_prefix,
         'bracket_stock':args.control_rollback,'domain':os.environ['ROS_DOMAIN_ID'],
         'runtime_profile':fingerprint,'matching_member':str(matching[0].relative_to(root)),
         'candidate_sha256':sha(args.archive),'all_members_sha256':member_hashes,
         'source_sha256':{p.name:sha(p) for p in (Path(__file__),Path(__file__).with_name('ros_userland.py'))},
         'basis':'Each control and traced wheel receives the same one tick, one service request and one subsequent OS signal. Capture application and teardown results separately.'})
    verdicts = {}
    for name, mode, signum in cases:
        directory = out / name
        try:
            if mode == 'stock' and not args.control_rollback:
                directory.mkdir()
                exercise_callbacks(root, None, dict(os.environ), directory, launch=mode, termination=signum,
                                   scope_prefix=args.scope_prefix)
            else:
                capture('callback', root, None, directory, launch=mode, termination=signum,
                        scope_prefix=args.scope_prefix)
            command = json.loads((directory/'command.json').read_bytes())
            assert '--profile' not in command and ('--strict' in command) == (mode == 'automatic')
            shutdown = json.loads((directory/'shutdown.json').read_bytes())
            assert shutdown['signal'] == signum.name and shutdown['sent_to_running_process'] and not shutdown['forced']
            markers = [json.loads(line) for line in (directory/'wheel.log').read_text().splitlines()
                       if line.startswith('{"event": "provider_ready"')]
            pid = json.loads((directory/'wheel-witness.json').read_bytes())['wheel_pid']
            assert len(markers) == int(mode == 'automatic')
            assert all(m['profile'] == fingerprint and m['process'].startswith(str(pid) + '-') for m in markers)
            verdicts[name] = {'functional':'pass', 'shutdown':shutdown,
                              'provider_ready_events':markers,
                              'rcLError_in_log':'RCLError' in (directory/'wheel.log').read_text()}
        except Exception as exc:
            (out / (name + '-driver.log')).write_text(traceback.format_exc())
            verdicts[name] = {'functional':'fail', 'error':f'{type(exc).__name__}: {exc}'}
        print(name, verdicts[name], flush=True)
    save(out/'matrix.json',verdicts)
    return int(any(row['functional']!='pass' for row in verdicts.values()))


if __name__ == '__main__':
    raise SystemExit(main())
