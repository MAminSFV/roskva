# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run the 4 × 3 rclpy V5 matrix on one Linux target with an actual OTLP/HTTP gateway."""
import argparse
import base64
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ipaddress
import os
from pathlib import Path
import platform
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler, Request
from zipfile import ZipFile

from gateway_usage import LinuxCounters, digest, save
from saturation import InputPressure
from target_score import FIXTURES, MODES, REGIMES, validate, validate_deployment, score_campaign

HERE = Path(__file__).resolve().parent
VERIFY = HERE.parent
sys.path.insert(0, str(VERIFY))
from recovery_smoke import start_agent
from ros_lifecycle import terminate


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(predicate, description, seconds=20):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError(description)
        time.sleep(0.025)


def own_listener(reader, parsed):
    """Match an IPv4/IPv6 loopback listener to an fd owned by the sampled process."""
    addr = ipaddress.ip_address(parsed.hostname)
    if not addr.is_loopback or os.readlink(reader.root / "ns/net") != reader.netns:
        raise ValueError("gateway must accept a numeric loopback address in the sampler's network namespace")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    sockets = set()
    for fd in (reader.root / "fd").iterdir():
        try:
            sockets.add(os.readlink(fd))
        except FileNotFoundError:
            continue
    table = reader.root / "net" / ("tcp" if addr.version == 4 else "tcp6")
    for row in table.read_text().splitlines()[1:]:
        fields = row.split()
        raw, port_hex = fields[1].split(":")
        if fields[3] != "0A" or int(port_hex, 16) != port or f"socket:[{fields[9]}]" not in sockets:
            continue
        address = b"".join(struct.pack("=I", int(raw[i:i+8], 16)) for i in range(0, len(raw), 8))
        bound = ipaddress.ip_address(address)
        if bound == addr or bound.is_unspecified:
            return {"address": str(bound), "port": port, "socket_inode": int(fields[9]),
                    "net_namespace": reader.netns, "process_identity": reader.process()["identity"]}
    return None


def wheel_arguments(directory, limits):
    return [str(HERE / "callable_probe.py"), str(directory / "edges.json"), str(HERE / "wheel.py"),
            "--periods", str(limits["periods"]), "--work-us", str(limits["work_us"]),
            "--witness", str(directory / "witness.json")]


def clean_baseline(args, plan, limits, directory):
    directory.mkdir()
    env = {k:v for k,v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    env.update(ROS_DOMAIN_ID=str(plan["domain"]), RMW_IMPLEMENTATION=plan["rmw"],
               ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST")
    command = [sys.executable, *wheel_arguments(directory, limits)]
    with (directory / "wheel.log").open("x") as log:
        child = subprocess.Popen(command, env=env, cwd=args.product_root, stdout=log, stderr=log)
        save(directory / "control.json", {"pid":child.pid, "command":command, "exe_sha256":digest(Path(sys.executable))})
        try:
            if child.wait(timeout=25+limits["periods"]/100) != 0:
                raise RuntimeError("ordinary wheel exited with failure")
        finally:
            terminate(child)


def verify_collector_config(reader, cfg):
    """Confirm one explicit local --config source on the observed Collector command."""
    args = os.fsdecode((reader.root / "cmdline").read_bytes()).split("\0")
    sources = [args[i+1] for i, arg in enumerate(args[:-1]) if arg == "--config"]
    sources.extend(arg.removeprefix("--config=") for arg in args if arg.startswith("--config="))
    if len(sources) != 1:
        raise ValueError("expected exactly one explicit --config on the measured gateway")
    source = Path(sources[0].removeprefix("file:"))
    actual = (reader.root / "root" / source.relative_to("/") if source.is_absolute() else reader.root / "cwd" / source)
    if not cfg.samefile(actual):
        raise ValueError("observed gateway config path and operator file differ")


def send_marker(env, name):
    with socket.create_connection(("127.0.0.1", int(env["ROSKVA_PORT"])), timeout=2) as sock:
        with sock.makefile("rb") as response:
            sock.sendall(env["ROSKVA_TOKEN"].encode() + b"\n")
            if response.readline() != b"OK\n":
                raise RuntimeError("agent rejected the timing witness")
            sock.sendall(json.dumps({"type":"health","reason":name,"count":1}).encode() + b"\n")


class Relay(BaseHTTPRequestHandler):
    """Record the original request and upstream HTTP result. Inject a scoped 503 during the fault."""
    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path not in ("/v1/traces", "/v1/logs", "/v1/metrics"):
            self.send_error(404)
            return
        size = int(self.headers.get("Content-Length", "-1"))
        if not 0 <= size <= 16 * 1024 * 1024:
            self.send_error(413)
            return
        body = self.rfile.read(size)
        began = time.monotonic_ns()
        refused = self.server.refusing.is_set()
        response = b""
        content_type = ""
        if refused:
            code = 503
        else:
            req = Request(self.server.endpoint + self.path, data=body, headers={"Content-Type":"application/x-protobuf"})
            try:
                with self.server.http.open(req, timeout=3) as reply:
                    code, response = reply.status, reply.read()
                    content_type = reply.headers.get_content_type()
            except HTTPError as exc:
                code, response = exc.code, exc.read()
            except OSError:
                code = 502
        packet = {"path":self.path,"began_ns":began,"ended_ns":time.monotonic_ns(),
                  "injected":refused,"status":code,"content_type":content_type,"protobuf_base64":base64.b64encode(body).decode(),
                  "response_base64":base64.b64encode(response).decode()}
        with self.server.lock:
            self.server.writer.write(json.dumps(packet)+"\n")
            self.server.writer.flush()
            if code == 200:
                self.server.accepted += 1
                if b"timing_target_armed" in body:
                    self.server.armed = True
        self.send_response(code)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length",str(len(response)))
        self.end_headers()
        try:
            self.wfile.write(response)
        except (BrokenPipeError, ConnectionResetError):
            pass


def process_row(reader):
    data=reader.process()
    hwm=[line.split() for line in (reader.root/"status").read_text().splitlines() if line.startswith("VmHWM:")]
    if len(hwm)!=1 or hwm[0][2]!="kB":
        raise ValueError("missing Linux process peak RSS")
    data["peak_rss_bytes"]=int(hwm[0][1])*1024
    return data


def sample(readers, interfaces):
    row={"begin_ns":time.monotonic_ns(),"errors":[],"roles":{}}
    for name,r in readers.items():
        try:
            row["roles"][name]=process_row(r)
        except (OSError, ValueError, IndexError) as exc:
            row["errors"].append(f"{name}: {exc}")
    try:
        row["interfaces"]=readers["gateway"].interfaces(interfaces)
    except (OSError, ValueError, KeyError) as exc:
        row["errors"].append(f"interfaces: {exc}")
    row["end_ns"]=time.monotonic_ns()
    return row


def target_case(args, plan, limits, directory, mode, regime, gateway_pid, endpoint):
    directory.mkdir()
    phases={}
    pressure=None
    samples=[]
    def mark(name):
        phases[name]={"steady_ns":time.monotonic_ns(),"unix_ns":time.time_ns()}
        save(directory/"phases.json",phases)
    with ExitStack() as stack:
        server=ThreadingHTTPServer(("127.0.0.1",0),Relay)
        server.daemon_threads=False
        server.endpoint=endpoint
        server.lock=threading.Lock()
        server.http=build_opener(ProxyHandler({}))
        server.refusing=threading.Event()
        server.accepted,server.armed=0,False
        server.writer=stack.enter_context((directory/"otlp.ndjson").open("x"))
        threading.Thread(target=server.serve_forever,daemon=True).start()
        stack.callback(server.server_close)
        stack.callback(server.shutdown)
        env={k:v for k,v in os.environ.items() if not k.startswith(("ROSKVA_","OTEL_"))}
        env.update(ROSKVA_TOKEN=secrets.token_hex(32), ROSKVA_PORT=str(free_port()), ROSKVA_SAMPLE_RATE="1",
                   OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{server.server_port}", ROSKVA_SCOPE=directory.name,
                   ROSKVA_INSTANCE=directory.name, ROS_DOMAIN_ID=str(plan["domain"]), RMW_IMPLEMENTATION=plan["rmw"],
                   ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST", NO_PROXY="127.0.0.1", PYTHONUNBUFFERED="1")
        agent=start_agent(args.product_root/"roskva-agent",env)
        stack.callback(terminate,agent)
        def launch(label,command):
            log=stack.enter_context((directory/(label+".log")).open("w"))
            p=subprocess.Popen(command,env=env,cwd=args.product_root,stdout=log,stderr=log)
            stack.callback(terminate,p)
            return p
        pids={"gateway":gateway_pid,"agent":agent.pid}
        if mode in ("graph","selected"):
            cmd=[sys.executable,"-m","observer","--interval","0.2"]
            if mode=="selected":
                cmd+=["--topic","/timing/ticks=std_msgs/msg/Int64"]
            pids["observer"]=launch("observer",cmd).pid
        prefix=[sys.executable]
        if mode=="callback":
            prefix += [str(args.product_root/"launch/roskva.py"),"run","--strict",
                       "--timer-deadline-ms", f"{limits['deadline_us'] // 1000}.{limits['deadline_us'] % 1000:03d}"]
        command = [*prefix, *wheel_arguments(directory, limits), "--campaign-dir", str(directory)]
        if mode=="selected":
            command.append("--require-reader")
        wheel=launch("wheel",command)
        pids["wheel"]=wheel.pid
        wait_for(lambda:(directory/"wheel-ready").exists() or wheel.poll() is not None,"wheel readiness")
        if wheel.poll() is not None or int((directory/"wheel-ready").read_text())!=wheel.pid:
            raise RuntimeError("wheel process identity did not match its launch")
        send_marker(env,"timing_target_armed")
        wait_for(lambda:server.armed,"real gateway acknowledgement before grid")
        readers={name:LinuxCounters(pid) for name,pid in pids.items()}
        before={name:digest(r.exe) for name,r in readers.items()}
        save(directory/"case.json",{"mode":mode,"regime":regime,"scope":directory.name,"pids":pids,"exe_before":before,"wheel_command":command})
        stop=threading.Event()
        def sampling():
            while not stop.wait(plan["sample_ms"]/1000):
                samples.append(sample(readers,plan["interfaces"]))
        def finish_sampling():
            stop.set()
            sampler.join(3)
        samples.append(sample(readers,plan["interfaces"]))
        sampler=threading.Thread(target=sampling,daemon=True)
        sampler.start()
        stack.callback(finish_sampling)
        if regime=="saturated":
            trigger=threading.Event()
            pressure=InputPressure(env,None,limits["periods"],time.monotonic_ns,trigger)
            pressure.thread.start()
            stack.callback(pressure.close)
        mark("begin")
        (directory/"begin").touch()
        try:
            if regime!="healthy":
                time.sleep(plan["fault_delay_ms"]/1000)
                mark("fault_begin")
                if regime=="outage":
                    server.refusing.set()
                    for _ in range(3):
                        send_marker(env,"timing_target_during_fault")
                        time.sleep(plan["outage_ms"]/3000)
                    server.refusing.clear()
                else:
                    trigger.set()
                    pressure.thread.join(10)
                    if pressure.thread.is_alive() or pressure.error:
                        raise RuntimeError(pressure.error or "pressure did not drain")
                    save(directory/"pressure.json",{"sessions":pressure.sessions,"rounds":pressure.rounds,"offered":pressure.offered,
                         "bursts":pressure.bursts,"pressure_drained_unix_ns":pressure.end_unix})
                mark("restored")
                send_marker(env,"timing_target_recovered")
            wait_for(lambda:(directory/"wheel-finished").exists() or wheel.poll() is not None,"wheel completion",limits["periods"]/100+15)
            if not (directory/"wheel-finished").exists():
                raise RuntimeError("wheel exited before completing the independent witness")
            # Keep the wheel/observer alive for the final complete counter sample and requested signals.
            time.sleep(plan["sample_ms"]/1000+0.02)
            finish_sampling()
            samples.append(sample(readers,plan["interfaces"]))
            after={name:digest(r.exe) for name,r in readers.items()}
            if before!=after:
                raise RuntimeError("sampled executable changed")
            save(directory/"exe-after.json",after)
            (directory/"release").touch()
            if wheel.wait(timeout=12)!=0:
                raise RuntimeError("wheel did not shut down cleanly")
            time.sleep(plan["export_drain_ms"]/1000)
        finally:
            server.refusing.clear()
            finish_sampling()
            with (directory/"samples.ndjson").open("w") as stream:
                for row in samples:
                    stream.write(json.dumps(row)+"\n")
            mark("end")


def run_stages(args, plan, limits, out, gateway_pid, endpoint, snapshot_gateway):
    """Use each control once, first as a prerequisite and then as its paired baseline."""
    for stage in ("ordinary", "off", "enabled"):
        for i in range(1, plan["repetitions"] + 1):
            if stage == "ordinary":
                directory = out / f"r{i:02d}-ordinary"
                try:
                    clean_baseline(args, plan, limits, directory)
                except Exception as exc:
                    save(directory / "error.json", {"error": repr(exc)})
                continue
            modes = ("off",) if stage == "off" else MODES[1:]
            for regime in REGIMES:
                for mode in modes:
                    directory = out / f"r{i:02d}-{regime}-{mode}"
                    try:
                        target_case(args, plan, limits, directory, mode, regime, gateway_pid, endpoint)
                    except Exception as exc:
                        save(directory / "error.json", {"error": repr(exc)})
                    print(directory.name, flush=True)
        save(out / "gateway-after.json", snapshot_gateway())
        report = score_campaign(out, through=stage)
        if stage == "enabled":
            return report
        save(out / f"{stage}-score.json", report)
        required = "ordinary_passed" if stage == "ordinary" else "pass"
        if report["baseline_status"] != required:
            return report


def verified_members(root, hashes):
    """Match the measured files and every profile the launcher can select."""
    profiles = Path("launch/profiles")
    expected = {name for name in hashes if Path(name).parent == profiles and name.endswith(".json")}
    actual = {p.relative_to(root).as_posix() for p in (root / profiles).glob("*.json")}
    if not expected or expected != actual:
        raise ValueError("runtime profile set differs from archive")
    # Keep this selection in sync with deployment/qualification.py. This file
    # is one of the eight pinned inputs and the acquisition kit runs standalone.
    members = {"roskva-agent": hashes["roskva-agent"]}
    members.update({name: value for name, value in hashes.items()
                    if name in {"roskva", "libroskva_profile.so", "native/launch_profile.py"} or
                    name.startswith(("observer/", "shared_io/", "launch/", "adapters/", "roskva_cli/"))})
    for folder in ("adapters", "roskva_cli"):
        for source in (root / folder).rglob("*.py"):
            if source.relative_to(root).as_posix() not in members:
                raise ValueError(f"unpackaged Python module in product: {source}")
    for name, value in members.items():
        path = root / name
        if path.resolve() != root.resolve() / name or not path.is_file() or digest(path) != value:
            raise ValueError(f"product differs from archive: {name}")
    return members


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("plan","product-root","reference-archive","out"):
        parser.add_argument("--"+name,type=Path,required=True)
    gw=parser.add_mutually_exclusive_group(required=True)
    gw.add_argument("--collector",type=Path,help="test-owned Collector executable with OTLP/HTTP and debug exporter")
    gw.add_argument("--gateway-pid",type=int,help="already running local gateway, sampled read-only")
    parser.add_argument("--gateway-endpoint",help="numeric loopback OTLP/HTTP base owned by that PID")
    parser.add_argument("--gateway-config",type=Path,help="operator gateway configuration, hashed locally")
    args=parser.parse_args()
    if sys.platform!="linux":
        parser.error("this procfs target runner requires Linux")
    plan=json.loads(args.plan.read_bytes())
    limits=json.loads((HERE/"example-limits.json").read_bytes())
    validate(plan,limits)
    validate_deployment(plan, platform.machine())
    if args.gateway_pid and (not args.gateway_config or not args.gateway_endpoint):
        parser.error("--gateway-pid requires --gateway-config and --gateway-endpoint")
    if args.collector and (args.gateway_config or args.gateway_endpoint):
        parser.error("the test-owned Collector generates its own endpoint and configuration")
    args.product_root=args.product_root.resolve(strict=True)
    out=args.out.resolve()
    out.mkdir(parents=True,exist_ok=False)
    (out/"plan.json").write_bytes(args.plan.read_bytes())
    (out/"wheel-limits.json").write_bytes((HERE/"example-limits.json").read_bytes())
    archive=args.reference_archive.resolve(strict=True)
    with ZipFile(archive) as z:
        manifest=json.loads(z.read("manifest.json"))
    members = verified_members(args.product_root, manifest["sha256"])
    with ExitStack() as stack:
        if args.collector:
            p=free_port()
            endpoint=f"http://127.0.0.1:{p}"
            cfg=out/"collector.yaml"
            cfg.write_text(f"receivers:\n  otlp:\n    protocols:\n      http:\n        endpoint: 127.0.0.1:{p}\nexporters:\n  debug:\n    verbosity: basic\nservice:\n  telemetry:\n    metrics:\n      level: none\n  pipelines:\n"+
                "".join(f"    {sig}: {{receivers: [otlp], exporters: [debug]}}\n" for sig in ("logs","metrics","traces")))
            log=stack.enter_context((out/"collector.log").open("w"))
            gw=subprocess.Popen([str(args.collector.resolve(strict=True)),"--config",str(cfg)],stdout=log,stderr=log)
            stack.callback(terminate,gw)
            gateway_pid=gw.pid
        else:
            gateway_pid=args.gateway_pid
            endpoint=args.gateway_endpoint or ""
            cfg=args.gateway_config.resolve(strict=True)
            if digest(cfg) != plan["deployment_config_sha256"]:
                raise ValueError("gateway config differs from predeclared input")
        parsed=urlsplit(endpoint)
        if parsed.scheme not in ("https","http") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("","/"):
            raise ValueError("provide a plain HTTP(S) OTLP base endpoint")
        gateway=LinuxCounters(gateway_pid)
        verify_collector_config(gateway,cfg)
        wait_for(lambda:own_listener(gateway,parsed),"gateway PID does not own the declared listener",8)
        listener=own_listener(gateway,parsed)
        # Hash the candidate and bench inputs and declare the entire campaign before a wheel starts.
        save(out/"manifest.json",{"schema":4,"plan_sha256":digest(out/"plan.json"),"limits_sha256":digest(out/"wheel-limits.json"),
             "core_sha256":digest(archive),"product_member_hashes":members,
             "fixture_hashes":{name:digest(HERE / name) for name in FIXTURES},
             "issued_unix_ns":time.time_ns(),"host":platform.uname()._asdict(),"os_release":platform.freedesktop_os_release(),
             "boot_id":gateway.boot, "load_average":os.getloadavg(),"cpuinfo":Path("/proc/cpuinfo").read_text(),
             "affinity":sorted(os.sched_getaffinity(0)),"scheduler":os.sched_getscheduler(0),
             "gateway_pid":gateway_pid,"gateway_sha256":digest(gateway.exe),"gateway_endpoint":endpoint,
             "gateway_kind":"test-owned debug Collector" if args.collector else "operator gateway",
             "gateway_config_sha256":digest(cfg),"listener":listener,
             "clean_controls":[f"r{i:02d}-ordinary" for i in range(1,plan["repetitions"]+1)],
             "cases":[f"r{i:02d}-{regime}-{mode}" for i in range(1,plan["repetitions"]+1) for regime in REGIMES for mode in MODES]})
        def snapshot_gateway():
            return {"listener": own_listener(gateway, parsed), "config_sha256": digest(cfg),
                    "exe_sha256": digest(gateway.exe)}

        result = run_stages(args, plan, limits, out, gateway_pid, endpoint.rstrip("/"), snapshot_gateway)
    verified_members(args.product_root, members)
    save(out/"score.json",result)
    print(result["qualification_verdict"])
    return 0 if result["qualification_verdict"]=="pass" else 1

if __name__=="__main__":
    raise SystemExit(main())
