# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Verify an extracted Linux core package with a real Lyrical wheel in a candidate userland."""
import argparse
import base64
from contextlib import ExitStack
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import re
import secrets
import signal
import socket
import subprocess
import sys
import sysconfig
import threading
import time
from zipfile import ZipFile


def save(path, value):
    with path.open('x') as file:
        json.dump(value, file, indent=2)
        file.write('\n')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def matches_target(manifest):
    if manifest['arch'] != 'armv7hf':
        return platform.machine() == manifest['arch']
    return (manifest['rust_target'] == 'armv7-unknown-linux-gnueabihf'
            and platform.machine() in ('armv7l', 'armv8l') and sys.maxsize == 2**31 - 1
            and sys.byteorder == 'little' and sysconfig.get_config_var('MULTIARCH') == 'arm-linux-gnueabihf')


def exercise_callbacks(root, profile, env, out, *, launch="explicit", termination=signal.SIGINT, shutdown_probe=None, scope_prefix="amd64"):
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rclpy.node import Node
    from std_msgs.msg import Int64

    namespace = '/' + scope_prefix.replace('-', '_') + '_candidate_wheel'
    if launch not in ("explicit", "stock", "automatic"):
        raise ValueError(f"unsupported launch mode {launch}")
    command = [sys.executable]
    if launch != "stock":
        command.extend([str(root/"launch/roskva.py"), "run", "--strict"])
        if launch == "explicit":
            command.extend(["--profile", str(profile)])
    if shutdown_probe is not None:
        command.extend(shutdown_probe.command_prefix(out))
    command.extend([str(root/"examples/wheel-controller/controller.py"), "--ros-args", "-r", "__ns:=" + namespace])
    save(out/'command.json', command)
    with (out/'wheel.log').open('xb') as log:
        child = subprocess.Popen(command, cwd=root, env=env, stdout=log, stderr=log)
        try:
            with rclpy.init():
                driver = Node('userland_witness', namespace=namespace)
                try:
                    feedback = []
                    ticks = driver.create_publisher(Int64, 'ticks', 10)
                    driver.create_subscription(Int64, 'last_tick', lambda msg: feedback.append(msg.data), 10)
                    client = driver.create_client(AddTwoInts, 'add')
                    if not client.wait_for_service(timeout_sec=30):
                        raise TimeoutError('wheel service discovery')
                    deadline = time.monotonic() + 30
                    while not (ticks.get_subscription_count() and driver.count_publishers(namespace+'/last_tick')):
                        if time.monotonic() >= deadline:
                            raise TimeoutError('wheel topic discovery')
                        rclpy.spin_once(driver, timeout_sec=0.05)
                    ticks.publish(Int64(data=71))
                    future = client.call_async(AddTwoInts.Request(a=19, b=23))
                    while child.poll() is None and time.monotonic() < deadline:
                        rclpy.spin_once(driver, timeout_sec=0.05)
                        if 71 in feedback and future.done():
                            value = future.result().sum
                            save(out/'wheel-witness.json', {'requested':[19,23], 'reply':value,
                                 'published_tick':71,'observed_feedback':feedback,'wheel_pid':child.pid})
                            if value != 42:
                                raise AssertionError('wrong service reply')
                            if shutdown_probe is not None:
                                shutdown_probe.wait_for_location(out, child)
                            return
                    raise TimeoutError('incorrect or missing tick or service reply')
                finally:
                    driver.destroy_node()
        finally:
            requested = child.poll() is None
            if requested:
                child.send_signal(termination)
            forced = False
            try:
                exit_code = child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                forced = True
                child.kill()
                exit_code = child.wait()
            save(out/"shutdown.json", {"signal": termination.name, "sent_to_running_process": requested,
                 "exit_code": exit_code, "forced": forced})


def stop(child):
    if child.poll() is None:
        child.send_signal(signal.SIGINT)
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def stock_window(agent, port, token, counts, lock):
    """Attach an independent health-only producer and mark a live stock control window."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and agent.poll() is None:
        try:
            sock = socket.create_connection(('127.0.0.1', port), timeout=1)
            break
        except ConnectionRefusedError:
            time.sleep(0.02)
    else:
        raise TimeoutError('stock window ingress readiness')
    try:
        sock.sendall(token.encode('ascii') + b'\n')
        with sock.makefile('rb') as reader:
            if reader.readline(4) != b'OK\n':
                raise RuntimeError('stock window authentication failed')
        def mark():
            with lock:
                before = counts.get('/v1/metrics', 0)
            sock.sendall(b'{"type":"health","reason":"stock_window_marker","count":1}\n')
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                with lock:
                    if counts.get('/v1/metrics', 0) >= before + 2:
                        return
                time.sleep(0.04)
            raise TimeoutError('stock window metric export')
        mark()
        return sock, mark
    except BaseException:
        sock.close()
        raise


def capture(kind, root, profile, out, *, launch="explicit", termination=signal.SIGINT, shutdown_probe=None, scope_prefix="amd64"):
    out.mkdir()
    lock = threading.Lock()
    counts = {}
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers['Content-Length']))
            with lock:
                with (out/'otlp.ndjson').open('a') as file:
                    file.write(json.dumps({'path':self.path,'protobuf_base64':base64.b64encode(body).decode()})+'\n')
                counts[self.path] = counts.get(self.path, 0) + 1
            self.send_response(200)
            self.send_header('Content-Type','application/x-protobuf')
            self.send_header('Content-Length','0')
            self.end_headers()

        def log_message(self, *_):
            pass

    with ExitStack() as stack:
        receiver = stack.enter_context(ThreadingHTTPServer(('127.0.0.1', 0), Receiver))
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        stack.callback(receiver.shutdown)
        with socket.socket() as probe:
            probe.bind(('127.0.0.1',0))
            port = probe.getsockname()[1]
        env = {k:v for k,v in os.environ.items() if not k.startswith(('ROSKVA_', 'OTEL_'))}
        env.update(ROSKVA_TOKEN=secrets.token_hex(32), ROSKVA_PORT=str(port), ROSKVA_SCOPE=scope_prefix+'-'+kind,
                   ROSKVA_SAMPLE_RATE='1', OTEL_EXPORTER_OTLP_ENDPOINT=f'http://127.0.0.1:{receiver.server_port}')
        agent_log = stack.enter_context((out/'agent.log').open('xb'))
        agent = subprocess.Popen([str(root/'roskva-agent'), 'serve'], env=env, cwd=root, stdout=agent_log, stderr=agent_log)
        stack.callback(stop, agent)
        if launch == 'stock':
            assert kind == 'callback'
            marker_socket, seal = stock_window(agent, port, env['ROSKVA_TOKEN'], counts, lock)
            stack.callback(marker_socket.close)
        if kind=='observer':
            command = [sys.executable, '-m', 'observer.ros_smoke', '--namespace', '/' + scope_prefix.replace('-', '_') + '_stock_wheel', '--forward']
            save(out/'command.json', command)
            with (out/'wheel.log').open('xb') as file:
                subprocess.run(command, cwd=root, env=env, stdout=file, stderr=subprocess.STDOUT, check=True, timeout=90)
        else:
            exercise_callbacks(root, profile, env, out, launch=launch, termination=termination,
                               shutdown_probe=shutdown_probe, scope_prefix=scope_prefix)
        expected = {'/v1/metrics','/v1/traces'} | ({'/v1/logs'} if kind=='observer' else set())
        if launch == 'stock':
            seal()
            expected = {'/v1/metrics'}
        deadline = time.monotonic()+12
        while time.monotonic()<deadline:
            with lock:
                if expected <= counts.keys():
                    break
            time.sleep(0.1)
        else:
            raise TimeoutError(f'missing expected OTLP signals, saw {counts}')
    save(out/'packet-counts.json', dict(counts))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--execution', choices=['native','emulated'], required=True)
    parser.add_argument('--scope-prefix', default='amd64', help='stable label for scoped ROS names and OTLP resources')
    parser.add_argument('--callback-mode', choices=['explicit','automatic'], default='explicit',
                        help='use the local test fingerprint or the default packaged selector')
    args=parser.parse_args()
    if not re.fullmatch('[a-z][a-z0-9-]{0,30}', args.scope_prefix):
        parser.error('scope prefix must start with a lower-case letter and contain only lower-case letters, digits or hyphens')
    out=args.out.resolve()
    out.mkdir(parents=True,exist_ok=False)
    root=out/'package'
    with ZipFile(args.archive) as archive:
        archive.extractall(root)
        manifest=json.loads(archive.read('manifest.json'))
    actual={name:sha(root/name) for name in manifest['sha256']}
    assert actual == manifest['sha256'] and matches_target(manifest)
    (root/'roskva-agent').chmod(0o755)
    save(out/'preflight.json',{'execution':args.execution,'scope_prefix':args.scope_prefix,'callback_mode':args.callback_mode,
        'arch':platform.machine(),'system':platform.platform(),
        'python':sys.version,'archive_sha256':sha(args.archive),'fixture_sha256':sha(Path(__file__)),
        'verified_member_count':len(actual),'verified_members_sha256':actual,
        'target_domain':os.environ['ROS_DOMAIN_ID'],'packaged_profiles':sorted(p.name for p in (root/'launch/profiles').glob('*.json'))})
    launcher=[sys.executable,str(root/'launch/roskva.py')]
    fp=out/'runtime-profile.json'
    with fp.open('xb') as file:
        subprocess.run([*launcher,'profile'],stdout=file,check=True)
    expected=json.loads(fp.read_bytes())
    matching_profiles=sorted(str(p.relative_to(root)) for p in (root/'launch/profiles').glob('*.json')
                             if json.loads(p.read_bytes()) == expected)
    matched=bool(matching_profiles)
    sentinel=out/'startup-marker'
    script=out/'application-sentinel.py'
    script.write_text(f'from pathlib import Path\nPath({str(sentinel)!r}).touch()\n')
    with (out/'packaged-profile.log').open('xb') as log:
        cmd=[*launcher,'run','--strict',str(script)]
        # Exercise profile admission with valid local transport settings. The
        # marker requires no collector, and the reserved port isolates this probe.
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            probe_env = dict(os.environ, ROSKVA_TOKEN=secrets.token_hex(32),
                             ROSKVA_PORT=str(reserved.getsockname()[1]))
            check=subprocess.run(cmd,env=probe_env,stdout=log,stderr=log)
    save(out/'automatic-profile.json',{'command':cmd,'runtime_matches':matched,'matching_members':matching_profiles,
        'exit':check.returncode,'target_started':sentinel.exists()})
    assert (check.returncode,sentinel.exists()) == ((0,True) if matched else (78,False))
    cases={}
    for kind in ('observer','callback'):
        try:
            capture(kind,root,fp,out/kind,scope_prefix=args.scope_prefix,launch=args.callback_mode)
            cases[kind]={'verdict':'pass'}
        except Exception as exc:
            cases[kind]={'verdict':'fail','error':f'{type(exc).__name__}: {exc}'}
        print(kind,cases[kind],flush=True)
    save(out/'trials.json',cases)
    return int(any(x['verdict']!='pass' for x in cases.values()))


if __name__=='__main__':
    raise SystemExit(main())
