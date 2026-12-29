# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run the layer's installer and its untouched entry point in a verified reference userland."""
import argparse
import base64
from hashlib import sha256
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import threading
import time


def checksummed(path):
    return sha256(path.read_bytes()).hexdigest()


def record(args):
    sys.path.insert(0,str(args.core_root / 'verification'))
    from emulated_replay import decode, fixture
    from recovery_smoke import Receiver
    recipe = args.checkout / 'deployment/yocto/meta-roskva/recipes-ros2/roskva/files'
    sys.path.insert(0,str(recipe))
    import stage_release
    out = args.out
    out.mkdir(parents=True,exist_ok=False)
    config = dict(line.rstrip().split('=',1) for line in args.config.read_text().splitlines() if '=' in line)
    config = {k:v.strip('"') for k,v in config.items()}
    receipt=json.loads((Path(config['S'])/'release.json').read_bytes())
    archive=args.image.resolve(strict=True)
    expected=Path(str(archive)+'.sha256sum').read_text().split()[0]
    assert checksummed(archive)==expected
    root=args.root.resolve(strict=True)
    observed=dict(machine=config['MACHINE'],tune=config['DEFAULTTUNE'],target=config['TARGET_SYS'],
       host=platform.platform(),image=archive.name,image_sha256=expected,
       kernel=platform.release(),interpreter=receipt['interpreter'],selected_loader=config['ROSKVA_GLIBC_LOADER'],
       os_files={f:stage_release.resolve_target(root,f).read_text() for f in
                 ['/etc/os-release','/usr/lib/os-release','/etc/issue','/etc/version']
                 if stage_release.resolve_target(root,f).is_file()},
       runner_sha256=checksummed(Path(__file__)),stage_release_sha256=checksummed(recipe/'stage_release.py'))
    agent_path=config['bindir']+'/roskva-agent'
    assert not (root/agent_path.lstrip('/')).exists()
    install=[sys.executable,str(recipe/'stage_release.py'),'install','--stage',config['S'],'--dest',str(root),
      '--root',str(root),'--base-libdir',config['base_libdir'],'--libdir',config['libdir'],'--bindir',config['bindir'],
      '--libexecdir',config['libexecdir'],'--observer-wrapper',str(recipe/'observer.sh.in'),
      '--loader',config['ROSKVA_GLIBC_LOADER']]
    check=subprocess.run(install,capture_output=True,text=True,timeout=15)
    observed['install']={'command':install,'exit':check.returncode,'stdout':check.stdout,'stderr':check.stderr}
    def save():
        (out/'receipt.json').write_text(json.dumps(observed,indent=2)+'\n')
    save()
    check.check_returncode()
    installed=root/(config['libexecdir'].lstrip('/')+'/roskva/roskva-agent' if config['ROSKVA_GLIBC_LOADER'] else agent_path.lstrip('/'))
    assert checksummed(installed)==receipt['installed_release_members']['roskva-agent']
    observed['agent_sha256']=checksummed(installed)
    if config['ROSKVA_GLIBC_LOADER']:
        observed['entry_script']=(root/agent_path.lstrip('/')).read_text()
    observed['image_host_arch']=platform.machine()
    handler={'qemuarm':'qemu-arm','qemux86-64':'qemu-x86_64'}.get(config['MACHINE'])
    entry=[agent_path]
    if handler:
        registration=Path('/proc/sys/fs/binfmt_misc')/handler
        if registration.exists():
            observed['execution']='QEMU user-mode through kernel binfmt_misc'
            observed['binfmt_registration']=registration.read_text()
            assert 'enabled' in observed['binfmt_registration']
        else:
            # AArch64 hosts can omit the ARM handler even without hardware AArch32.
            # Keep the test-only emulator separate from the staged package files.
            source=Path(shutil.which(handler+'-static'))
            destination=root/'qualification-qemu-static'
            assert not destination.exists() and not config['ROSKVA_GLIBC_LOADER']
            shutil.copy2(source,destination)
            entry=['/qualification-qemu-static',agent_path]
            observed['execution']='explicit static QEMU user-mode'
            observed['emulator_sha256']=checksummed(destination)
    else:
        assert platform.machine()=='aarch64' and config['TARGET_ARCH']=='aarch64'
        observed['execution']='native ARM64 ISA, Debian build-host kernel'
    args0=['chroot','--userspec=65534:65534',str(root),*entry]
    version=subprocess.run(['sudo',*args0,'--version'],capture_output=True,text=True,timeout=20)
    observed['version_probe']=dict(exit=version.returncode,stdout=version.stdout,stderr=version.stderr)
    save()
    version.check_returncode()
    start=time.time_ns()
    marker=f"yocto-reference-{config['MACHINE']}-{start}"
    events=fixture(start,marker)
    lines=''.join(json.dumps(event)+'\n' for event in events)
    (out/'input.ndjson').write_text(lines)
    with ThreadingHTTPServer(('127.0.0.1',0),Receiver) as server:
        server.signals,server.changed=[],threading.Condition()
        t=threading.Thread(target=server.serve_forever,daemon=True)
        t.start()
        cmd=['sudo','env',f'OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:{server.server_port}','NO_PROXY=127.0.0.1',
             *args0,'replay']
        try:
            result=subprocess.run(cmd,input=lines,text=True,capture_output=True,timeout=30)
        finally:
            server.shutdown()
            t.join(timeout=2)
        signals=list(server.signals)
    with (out/'otlp.ndjson').open('w') as stream:
        for route,data in signals:
            stream.write(json.dumps(dict(path=route,protobuf_base64=base64.b64encode(data).decode()))+'\n')
    values=decode(signals)
    expected_values={'graph_nodes':[2],'logs_body_and_severity':[[marker,13]],
                     'spans_name_and_duration_ns':[['ros2.executor.dispatch',2_000_000]]}
    observed.update(command=cmd,exit=result.returncode,stdout=result.stdout,stderr=result.stderr,
                    routes=[route for route,_ in signals],decoded=values,
                    verdict='pass' if result.returncode==0 and values==expected_values else 'fail')
    save()
    assert observed['verdict']=='pass', observed


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for flag in ('checkout','core-root','config','image','root','out'):
        p.add_argument('--'+flag,type=Path,required=True)
    if not __debug__:
        p.error('run with assertions enabled')
    record(p.parse_args())
