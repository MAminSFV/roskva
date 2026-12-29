# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Boot a disposable copy of the official reference filesystem with its actual kernel."""
import argparse
import base64
import hashlib
from http.server import ThreadingHTTPServer
import json
import socket
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time


MACHINES = {
    "qemuarm64": ("qemu-system-aarch64", "virt", "cortex-a57", "ttyAMA0", "aarch64", "device"),
    "qemuarm": ("qemu-system-arm", "virt,highmem=off", "cortex-a15", "ttyAMA0", "armv7l", "device"),
    "qemux86-64": ("qemu-system-x86_64", "q35,i8042=off", "IvyBridge", "ttyS0", "x86_64", "pci"),
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(args):
    sys.path.insert(0,str(args.core_root/'verification'))
    from emulated_replay import decode, fixture
    from recovery_smoke import Receiver
    out=args.out.resolve()
    out.mkdir(parents=True,exist_ok=False)
    scratch=args.scratch.resolve()
    scratch.mkdir(parents=True,exist_ok=False)
    expected_kernel=args.kernel_checksum.read_text().split()[0]
    assert sha(args.kernel)==expected_kernel
    assert sha(args.rootfs_archive)==Path(str(args.rootfs_archive)+'.sha256sum').read_text().split()[0]
    root=scratch/'root'
    # Preserve the reference image's symlinks and existing FIFO entries.
    subprocess.run(['cp','-al','--no-preserve=ownership',str(args.root),str(root)],check=True)
    entrypoint=root/'usr/bin/roskva-agent'
    agent_rel='usr/libexec/roskva/roskva-agent' if args.machine=='qemux86-64' else 'usr/bin/roskva-agent'
    agent=root/agent_rel
    assert sha(agent)==args.agent_sha256
    start=time.time_ns()
    marker=f'yocto-boot-{args.machine}-{start}'
    lines=''.join(json.dumps(e)+'\n' for e in fixture(start,marker))
    (out/'input.ndjson').write_text(lines)
    assert not (root/'qualification-input.ndjson').exists() and not (root/'qualification-init').exists()
    (root/'qualification-input.ndjson').write_text(lines)
    with ThreadingHTTPServer(('127.0.0.1',0),Receiver) as sink:
        sink.signals,sink.changed=[],threading.Condition()
        serving=threading.Thread(target=sink.serve_forever,daemon=True)
        serving.start()
        init=root/'qualification-init'
        init.write_text('''#!/bin/sh
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs devtmpfs /dev
exec >/dev/console 2>&1
echo QUALIFICATION_START
uname -a
echo QUALIFICATION_MACHINE="$(uname -m)"
cat /etc/issue || true
sha256sum /__QA_ELF__
/usr/bin/roskva-agent --version
ip link set lo up
ip link set eth0 up
ip addr add 10.0.2.15/24 dev eth0
ip route add default via 10.0.2.2
ip addr show eth0
export OTEL_EXPORTER_OTLP_ENDPOINT=http://10.0.2.2:__QA_PORT__
export NO_PROXY=10.0.2.2
/usr/bin/roskva-agent replay < /qualification-input.ndjson
result=$?
echo QUALIFICATION_AGENT_EXIT=$result
sync
poweroff -f
'''.replace('__QA_PORT__',str(sink.server_port)).replace('__QA_ELF__',agent_rel))
        init.chmod(0o755)
        fs=scratch/'boot.ext4'
        with fs.open('wb') as stream:
            stream.truncate(1024**3)
        subprocess.run(['mkfs.ext4','-q','-F','-d',str(root),str(fs)],check=True,timeout=90)
        emulator,machine,cpu,console,expected_arch,bus=MACHINES[args.machine]
        disk=['-drive',f'file={fs},format=raw,if=virtio'] if args.machine=='qemuarm64' else [
            '-drive',f'file={fs},format=raw,if=none,id=root','-device',f'virtio-blk-{bus},drive=root']
        cmd=[emulator,'-machine',machine+',accel=tcg','-cpu',cpu,'-m',f'{args.memory_mib}M','-smp',
             '2' if args.machine=='qemuarm64' else '1','-kernel',str(args.kernel),*disk,'-netdev','user,id=qualification',
             '-device',f'virtio-net-{bus},netdev=qualification','-append',f'console={console} root=/dev/vda rw rootwait net.ifnames=0 init=/qualification-init',
             '-display','none','-serial','stdio','-monitor','none','-no-reboot']
        try:
            with (out/'serial.log').open('w') as serial:
                proc=subprocess.run(cmd,stdout=serial,stderr=subprocess.STDOUT,timeout=120)
        finally:
            sink.shutdown()
            serving.join(timeout=2)
        signals=list(sink.signals)
    raw=out/'otlp.ndjson'
    with raw.open('w') as stream:
        for path,body in signals:
            stream.write(json.dumps(dict(path=path,protobuf_base64=base64.b64encode(body).decode()))+'\n')
    decoded=decode(signals)
    log=(out/'serial.log').read_text(errors='replace')
    good=proc.returncode==0 and 'QUALIFICATION_AGENT_EXIT=0' in log and f'QUALIFICATION_MACHINE={expected_arch}' in log and args.agent_sha256 in log and decoded=={
        'graph_nodes':[2],'logs_body_and_severity':[[marker,13]],'spans_name_and_duration_ns':[['ros2.executor.dispatch',2000000]]}
    result=dict(verdict='pass' if good else 'fail',kernel_sha256=expected_kernel,
        original_rootfs_sha256=sha(args.rootfs_archive),agent_sha256=sha(agent),rootfs_mode=args.provenance,
        machine=args.machine, kernel_arch=expected_arch, entrypoint_sha256=sha(entrypoint),
        command=cmd,host=platform.platform(),qemu=subprocess.check_output([emulator,'--version'],text=True).splitlines()[0],
        qemu_exit=proc.returncode,export_routes=[p for p,_ in signals],decoded=decoded,
        isolated_build_network_interfaces=[name for _,name in socket.if_nameindex()],start_unix_ns=start)
    (out/'receipt.json').write_text(json.dumps(result,indent=2)+'\n')
    if not good:
        raise RuntimeError('booted reference did not match the expected independent OTLP and serial witnesses')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for flag in ['core-root','out','scratch','root','rootfs-archive','kernel','kernel-checksum']:
        p.add_argument('--'+flag,type=Path,required=True)
    p.add_argument('--agent-sha256',required=True)
    p.add_argument('--provenance',required=True)
    p.add_argument('--machine',choices=MACHINES,default='qemuarm64')
    p.add_argument('--memory-mib',type=int,choices=(256,384,512,768),default=768)
    if not __debug__:
        p.error('Python assertions must be enabled')
    run(p.parse_args())
