# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run native SROS2 controls using the locked RoboStack Cyclone libraries in a read-only userland."""
import argparse
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for name in ('project', 'pixi', 'core', 'archive', 'fixture', 'decoder', 'out'):
        ap.add_argument('--'+name, type=Path, required=True)
    ap.add_argument('--image', required=True, help='local platform image pinned by digest')
    ap.add_argument('--domain', type=int, required=True)
    ap.add_argument('--variant', choices=['literal', 'wildcard', 'default-deny'], default='literal')
    ap.add_argument('--discover-types', action='store_true')
    args = ap.parse_args()
    if '@sha256:' not in args.image or not 0 <= args.domain <= 230:
        ap.error('pin an image and isolated domain')
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    with ZipFile(args.archive) as archive:
        members = [entry for entry in archive.infolist() if not entry.is_dir()]
        for member in members:
            if archive.read(member) != (args.core / member.filename).read_bytes():
                raise ValueError(f'installed archive differs at {member.filename}')
    fixture = args.fixture.resolve(strict=True)
    spec = importlib.util.spec_from_file_location('access_fixture', fixture)
    access = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(access)
    policy = access.policy_variant(fixture.with_name('policy.xml'), out/'policy.xml', args.variant)
    inspection = subprocess.check_output(['sudo', 'docker', 'image', 'inspect', '--platform', 'linux/arm64', args.image])
    image = json.loads(inspection)[0]
    (out/'input.json').write_text(json.dumps({'image':args.image, 'image_id':image['Id'], 'arch':image['Architecture'],
        'domain':args.domain, 'variant':args.variant, 'mode':'discovered' if args.discover_types else 'typed',
        'core_sha256':digest(args.archive), 'policy_sha256':digest(policy), 'fixture_sha256':digest(fixture),
        'pixi_lock_sha256':digest(args.project/'pixi.lock'), 'agent_sha256':digest(args.core/'roskva-agent'),
        'verified_members':len(members),'plan_sha256':digest(Path(__file__)), 'stock_fixture_sha256':digest(HERE/'stock.py')}, indent=2)+'\n')
    with tempfile.TemporaryDirectory(prefix='ros-sec-') as temp:
        keys = Path(temp)/'key-store'
        env = dict(os.environ, ROS_DOMAIN_ID=str(args.domain))
        with (out/'provision.log').open('x') as log:
            for cmd in (['ros2','security','create_keystore',str(keys)], ['ros2','security','generate_artifacts','-k',str(keys),
                        '-p',str(policy),'-e','/access/source','/access/witness','/access/observer']):
                subprocess.run(cmd,env=env,check=True,stdout=log,stderr=subprocess.STDOUT)
        command = ['sudo','docker','run','--rm','--pull','never','--platform','linux/arm64','--network','none','--read-only',
                   '--cap-drop','ALL','--security-opt','no-new-privileges','--user',f'{os.getuid()}:{os.getgid()}',
                   '--tmpfs','/tmp','-e','HOME=/tmp','-e','PYTHONDONTWRITEBYTECODE=1','-e','RMW_IMPLEMENTATION=rmw_cyclonedds_cpp',
                   '-e','ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST','-e',f'ROS_DOMAIN_ID={args.domain}',
                   '-e','SSL_CERT_FILE=/trial/project/.pixi/envs/default/ssl/cacert.pem']
        for src,dst,read_only in [(args.project,'/trial/project',True),(args.pixi,'/probe/pixi',True),(args.core,'/product',True),
                                (fixture.parent,'/referee/security',True),(HERE,'/runner',True),(args.decoder,'/decoder',True),
                                (keys,'/keys',True),(out,'/results',False)]:
            command += ['-v',str(src.resolve())+':'+dst+(':ro' if read_only else ':rw')]
        command += ['-w','/trial/project',args.image,'/probe/pixi','run','--no-config','--as-is','bash','-euc',
                    'python /runner/stock.py > /results/stock-before.json; rc=0; python -c '
                    '\'import runpy,sys; sys.path.insert(0,"/decoder"); sys.argv[0]="/referee/security/access.py"; '
                    'runpy.run_path(sys.argv[0], run_name="__main__")\' '
                    '--product-root /product --agent /product/roskva-agent --out /results/result.json '
                    '--keystore /keys --rmw rmw_cyclonedds_cpp "$@" || rc=$?; '
                    'python /runner/stock.py > /results/stock-after.json; exit "$rc"','access','--variant',args.variant,
                    '--domain',str(args.domain)]
        if args.discover_types:
            command.append('--discover-types')
        with (out/'run.log').open('x') as log:
            proc = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=120)
        (out/'exit.txt').write_text(str(proc.returncode)+'\n')
        if (out/'stock-before.json').read_bytes() != (out/'stock-after.json').read_bytes():
            raise RuntimeError('stock application or dependency identity changed')
        return proc.returncode

if __name__ == '__main__':
    raise SystemExit(main())
