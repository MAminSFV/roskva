# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run an unmodified release binary natively in pinned plain Linux ARM64 userlands."""
import argparse
import base64
import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time
import zipfile

PINS = {
    'debian-13': 'debian@sha256:3cda3ca472ce45507a5109c6a3907093e24d9ae67d55954c9a07a45665dafba2',
    'ubuntu-24.04': 'ubuntu@sha256:562111b88caa79c71391c0c4d3c2114a7d5c35915c20561fd893cb1e07929e6b',
}


def command(args, **kwargs):
    return subprocess.run(args, text=True, capture_output=True, timeout=40, **kwargs)


def checked(args):
    return command(args, check=True).stdout.strip()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run(args, tag, image):
    from emulated_replay import decode, fixture
    from recovery_smoke import Receiver
    out = args.out / tag
    out.mkdir()
    docker = ['sudo', 'docker']
    inspect, = json.loads(checked(docker + ['image', 'inspect', image]))
    # Docker's containerd image store holds the exact bytes selected at pull.
    # Cross-check both content addresses and the running image's config digest.
    def cached(digest):
        body = subprocess.check_output(['sudo','ctr','-n','moby','content','get',digest], timeout=10)
        assert 'sha256:'+sha(body) == digest
        return json.loads(body)
    manifest = cached(image.split('@')[1])
    members = [entry for entry in manifest['manifests'] if entry.get('platform', {}).get('os')=='linux'
               and entry['platform']['architecture']=='arm64']
    assert len(members)==1 and inspect['Architecture']=='arm64'
    assert image in inspect['RepoDigests']
    config_digest = cached(members[0]['digest'])['config']['digest']
    config = cached(config_digest)
    assert config['architecture'] == inspect['Architecture']
    assert config['rootfs']['diff_ids'] == inspect['RootFS']['Layers']
    binary = args.product_root/'roskva-agent'
    with zipfile.ZipFile(args.archive) as archive:
        zipped = archive.read(binary.name)
        artifact = json.loads(archive.read('manifest.json'))
        assert sha(zipped)==sha(binary.read_bytes())==artifact['sha256'][binary.name]
    fmt = Path('/proc/sys/fs/binfmt_misc')
    handlers = {p.name:p.read_text().strip() for p in fmt.iterdir() if p.name not in ('register','status')}
    assert platform.machine()=='aarch64' and not any('qemu' in text.lower() for text in handlers.values())
    base = docker + ['run','--rm','--platform','linux/arm64','--read-only','--cap-drop=ALL',
                     '--security-opt=no-new-privileges','--user','65534:65534','--network','host',
                     '--mount',f'type=bind,source={binary},target=/probe/agent,readonly']
    evidence = dict(scope='native-ISA userland release-agent ABI and synthetic three-signal OTLP replay',
                    tag=tag, pin=image, platform_manifest=members[0], config_digest=config_digest,rootfs_layers=inspect['RootFS']['Layers'],
                    guest_kernel=platform.release(), guest_machine=platform.machine(), binfmt_handlers=handlers,
                    archive_sha256=sha(args.archive.read_bytes()),agent_sha256=sha(zipped),
                    fixture_source_sha256=sha((args.product_root/'verification/emulated_replay.py').read_bytes()),
                    runner_sha256=sha(Path(__file__).read_bytes()),run_unix_ns=time.time_ns())
    inspection = command(base + [image, 'sh','-c',
        'cat /etc/os-release; uname -smr; getconf GNU_LIBC_VERSION; dpkg --print-architecture; '
        'dpkg-query -W libc6 libgcc-s1; ls -l /lib/ld-linux-aarch64.so.1; '
        'sha256sum /probe/agent; ldd -v /probe/agent; /probe/agent --version'])
    evidence['loader_probe'] = dict(returncode=inspection.returncode, stdout=inspection.stdout, stderr=inspection.stderr)
    elf = checked(['readelf','-W','--file-header','--program-headers','--dynamic','--version-info',str(binary)])
    (out/'elf.txt').write_text(elf+'\n')
    assert 'AArch64' in elf
    token = 'abi-'+tag+'-'+str(evidence['run_unix_ns'])
    events = fixture(time.time_ns(),token)
    with ThreadingHTTPServer(('127.0.0.1',0),Receiver) as receiver:
        receiver.changed,receiver.signals=threading.Condition(),[]
        worker=threading.Thread(target=receiver.serve_forever,daemon=True)
        worker.start()
        try:
            env = ['-e',f'OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:{receiver.server_port}',
                   '-e','NO_PROXY=127.0.0.1','-e',f'ROSKVA_SCOPE={token}']
            with (out/'input.ndjson').open('w') as stream:
                for item in events:
                    stream.write(json.dumps(item)+'\n')
            run = command(base + ['-i',*env,image,'/probe/agent','replay'],input=(out/'input.ndjson').read_text())
        finally:
            receiver.shutdown()
            worker.join(timeout=3)
        receipts = list(receiver.signals)
    with (out/'otlp.ndjson').open('w') as stream:
        for route,body in receipts:
            stream.write(json.dumps(dict(path=route,protobuf_base64=base64.b64encode(body).decode()))+'\n')
    decoded = decode(receipts)
    evidence.update(decoded=decoded,agent_run=dict(returncode=run.returncode,stdout=run.stdout,stderr=run.stderr),
                    routes=[r for r,_ in receipts])
    expected = {'graph_nodes':[2],'logs_body_and_severity':[[token,13]],
                'spans_name_and_duration_ns':[['ros2.executor.dispatch',2_000_000]]}
    evidence['verdict'] = 'pass' if inspection.returncode==0 and run.returncode==0 and decoded==expected else 'fail'
    (out/'receipt.json').write_text(json.dumps(evidence,indent=2)+'\n')
    return evidence['verdict']=='pass'


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--product-root',type=Path,required=True)
    p.add_argument('--archive',type=Path,required=True)
    p.add_argument('--out',type=Path,required=True)
    args=p.parse_args()
    if not __debug__:
        p.error('Python assertions must be enabled')
    args.product_root=args.product_root.resolve(strict=True)
    sys.path.insert(0,str(args.product_root/'verification'))
    args.out.mkdir(parents=True,exist_ok=False)
    results = {tag:run(args,tag,pin) for tag,pin in PINS.items()}
    print(json.dumps(results))
    return 0 if all(results.values()) else 1


if __name__=='__main__':
    sys.exit(main())
