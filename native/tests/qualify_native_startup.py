# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Verify Linux kernel-observed container starts across mismatch, fallback and application faults."""
import argparse
import faulthandler
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from zipfile import ZipFile

import rclpy
from rclpy.executors import SingleThreadedExecutor
from ament_index_python.packages import get_package_prefix
from composition_interfaces.srv import LoadNode
from std_srvs.srv import SetBool
from evidence import Evidence, collector, free_port, start
from workload_process import mapped_files


UNCONFIRMED = ('strict-unconfirmed-fault', 'permissive-unconfirmed-fault')
CASES = ('ordinary', 'strict-mismatch', 'fallback', 'ordinary-fault', 'matched-fault', *UNCONFIRMED)
MISMATCH = 'runtime binary fingerprint differs from evidence'
SELECTED = 'selected tested native profile'


def write(path, content):
    with path.open('x') as output:
        json.dump(content, output, indent=2)
        output.write('\n')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def execs(out, paths):
    records = []
    for file in sorted(out.glob('exec.*')):
        for line in file.read_text().splitlines():
            if line.startswith(('execve(', 'execveat(')) and re.search(r'= 0$', line):
                matched = re.match(r'(?:execve\(|execveat\([^,]+, )"([^"\\]+)"', line)
                if not matched:
                    raise ValueError(f'cannot identify successful exec from {line}')
                executable = matched.group(1)
                workload = executable == str(paths['container'])
                if executable in ('/lib/ld-linux-aarch64.so.1', '/lib64/ld-linux-x86-64.so.2'):
                    argv = [executable, '--preload', str(paths['provider']), str(paths['container'])]
                    workload = line[matched.end():].startswith(', ' + json.dumps(argv)[:-1] + ',')
                records.append({'pid': int(file.suffix[1:]), 'executable': executable, 'workload': workload})
    return records


def run_case(name, args, paths, domain, tracer):
    out = args.out/name
    out.mkdir()
    environment = {k:v for k,v in os.environ.items() if not k.startswith(('OTEL_', 'ROSKVA_'))}
    environment.update(ROS_DOMAIN_ID=str(domain), ROS_AUTOMATIC_DISCOVERY_RANGE='LOCALHOST',
                       ROSKVA_TOKEN=secrets.token_hex(24), ROSKVA_PORT=str(free_port()),
                       ROSKVA_NATIVE_REPORT=str(out/'native-report.txt'))
    container, stock, provider = [paths[k] for k in ('container','stock','provider')]
    argv = ['--executor-type', 'single-threaded', '--ros-args', '-r', '__node:=startup_container']
    command = [str(container), *argv]
    if not name.startswith('ordinary'):
        command = [sys.executable, str(paths['launcher']), 'run']
        if name not in ('fallback', 'permissive-unconfirmed-fault'):
            command.append('--strict')
        if name in ('fallback', 'strict-mismatch'):
            command.extend(['--provider',str(stock)])
        command.extend(['--',*argv])
    traced_command = [tracer,'-ff','-s','512','--trace=execve,execveat','--status=successful',
                      '-o',str(out/'exec'),*command]
    result = {'name':name,'domain':domain,'command':traced_command,'expected_container_starts':int(name!='strict-mismatch')}
    process = None
    trace = Evidence(entity=None)
    try:
        with ExitStack() as stack:
            if name in UNCONFIRMED:
                # A real producer can connect and send its credential, but no
                # handshake acknowledgement or record acceptance is possible.
                listener = stack.enter_context(socket.create_server(('127.0.0.1', 0)))
                listener.settimeout(5)
                environment['ROSKVA_PORT'] = str(listener.getsockname()[1])
            if name == 'matched-fault':
                environment['OTEL_EXPORTER_OTLP_ENDPOINT'] = collector(stack,trace)
                start(stack,[str(paths['agent']), 'serve'],environment)
            log = stack.enter_context((out/'workload.log').open('xb'))
            process = subprocess.Popen(traced_command, env=environment, start_new_session=True, stdout=log, stderr=log)

            def stop():
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=8)
            stack.callback(stop)
            if name != 'strict-mismatch':
                context = rclpy.Context()
                rclpy.init(context=context,domain_id=domain)
                stack.callback(context.try_shutdown)
                node = rclpy.create_node('encoder_witness', context=context)
                stack.callback(node.destroy_node)
                executor = SingleThreadedExecutor(context=context)
                stack.callback(executor.shutdown)
                # Spin with the same explicitly isolated context as the witness node.
                executor.add_node(node)
                client = node.create_client(LoadNode,'/startup_container/_container/load_node')
                load = LoadNode.Request(package_name='roskva_startup_fixture', plugin_name='wheel::StartupFixture')
                loaded = call(executor,client,load)
                result['loaded'] = {'success':loaded.success,'name':loaded.full_node_name,'error':loaded.error_message}
                assert loaded.success, result['loaded']
                service = node.create_client(SetBool,'/wheel/encoder')
                answer = call(executor,service,SetBool.Request(data=False))
                result['healthy_reply'] = {'success':answer.success,'message':answer.message}
                assert answer.success and answer.message == 'encoder ready'
                ids = [row['pid'] for row in execs(out, paths) if row['workload']]
                assert len(ids) == 1, ids
                pid = ids[0]
                mapped = mapped_files(pid)
                result['mapped_files'] = {k:str(p) for k,p in paths.items() if k in ('container','stock','provider','fixture') and p in mapped}
                result['workload_pid'] = pid
                expected = {'container','fixture','provider' if name=='matched-fault' or name in UNCONFIRMED else 'stock'}
                assert set(result['mapped_files']) == expected, result['mapped_files']
                if name == 'matched-fault':
                    deadline = time.monotonic()+10
                    while time.monotonic()<deadline and not any(row.get('ros2.entity')=='/wheel/encoder' for row in trace.snapshot()):
                        time.sleep(0.05)
                    result['pre_fault_service_spans'] = [row for row in trace.snapshot() if row.get('ros2.entity')=='/wheel/encoder']
                    assert len(result['pre_fault_service_spans']) == 1
                if name in UNCONFIRMED:
                    conn, _ = listener.accept()
                    with conn:
                        conn.settimeout(5)
                        with conn.makefile('rb') as incoming:
                            assert incoming.readline(258) == environment['ROSKVA_TOKEN'].encode() + b'\n'
                    result['monitoring_before_fault'] = {'provider_handshake_received': True,
                                                         'acknowledgements_sent': 0}
                if name.endswith('-fault'):
                    service.call_async(SetBool.Request(data=True))
                else:
                    os.kill(pid,signal.SIGINT)
            result['process_exit'] = process.wait(timeout=15)
        diagnostic = (out/'workload.log').read_text()
        result['exec_events'] = execs(out, paths)
        result['container_starts'] = sum(r['workload'] for r in result['exec_events'])
        assert result['container_starts'] == result['expected_container_starts']
        if name in ('fallback','strict-mismatch'):
            assert MISMATCH in diagnostic and SELECTED not in diagnostic
        if name == 'matched-fault' or name in UNCONFIRMED:
            assert SELECTED in diagnostic and MISMATCH not in diagnostic
        if name.endswith('-fault'):
            assert result['process_exit'] == -signal.SIGABRT, result['process_exit']
            assert diagnostic.count('wheel fixture raising encoder exception')==1 and 'wheel encoder disconnected' in diagnostic
        else:
            assert result['process_exit'] == (78 if name=='strict-mismatch' else 0)
        result['verdict'] = 'pass'
    except Exception as exc:
        result['verdict'] = 'fail'
        result['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        result['exec_events'] = execs(out, paths)
        result['container_starts'] = sum(row['workload'] for row in result['exec_events'])
        write(out/'result.json',result)
    return result['verdict']


def call(executor, client, request):
    if not client.wait_for_service(timeout_sec=15):
        raise TimeoutError(client.srv_name)
    pending = client.call_async(request)
    executor.spin_until_future_complete(pending, timeout_sec=8)
    if not pending.done():
        raise TimeoutError(client.srv_name)
    return pending.result()


def main():
    faulthandler.enable()
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('bundle','reference-archive','agent','out'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--first-domain',type=int,default=91)
    args=parser.parse_args()
    if sys.platform!='linux' or not 0<=args.first_domain<=229-len(CASES)+1 or not __debug__:
        parser.error('requires Linux, an available seven-domain block and enabled assertions')
    tracer=shutil.which('strace')
    if not tracer:
        parser.error('requires strace to independently count successful execs in the workload tree')
    args.out=args.out.resolve()
    args.out.mkdir(parents=True,exist_ok=False)
    resource.setrlimit(resource.RLIMIT_CORE, (0,0))
    paths={'container':Path(get_package_prefix('rclcpp_components'))/'lib/rclcpp_components/component_container',
           'stock':Path(get_package_prefix('rclcpp'))/'lib/librclcpp.so',
           'fixture':Path(get_package_prefix('roskva_startup_fixture'))/'lib/libstartup_fixture.so',
           'provider':args.bundle/'lib/librclcpp.so','launcher':args.bundle/'launch_profile.py',
           'profile':args.bundle/'profile.json','agent':args.agent,'driver':Path(__file__),'strace':Path(tracer)}
    paths={k:p.resolve(strict=True) for k,p in paths.items()}
    with ZipFile(args.reference_archive) as archive:
        member_hashes={info.filename:hashlib.sha256(archive.read(info)).hexdigest() for info in archive.infolist()}
        assert all(digest(args.bundle/name)==value for name,value in member_hashes.items())
    write(args.out/'manifest.json',{'started_utc':datetime.now(timezone.utc).isoformat(),'cases':CASES,
             'archive_sha256':digest(args.reference_archive),'bundle_members_checked':member_hashes,
             'inputs':{k:{'path':str(p),'sha256':digest(p)} for k,p in paths.items()},
             'first_domain':args.first_domain,'mismatch':'explicit stock DSO supplied as proposed private provider',
             'post_start_fault':'uncaught application exception in a service invoked after a witnessed healthy service reply'})
    verdicts={}
    for offset,name in enumerate(CASES):
        print("Starting", name, flush=True)
        verdicts[name]=run_case(name,args,paths,args.first_domain+offset,tracer)
        print(name,verdicts[name],flush=True)
    write(args.out/'matrix.json',verdicts)
    return int(any(row!='pass' for row in verdicts.values()))


if __name__=='__main__':
    raise SystemExit(main())
