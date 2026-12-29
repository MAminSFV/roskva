# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check live rclcpp dispatch, Mimir counts and a C++ rosout record at the real gateway."""
from collections import Counter
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
from zipfile import ZipFile

import rclpy
from composition_interfaces.srv import LoadNode
from std_srvs.srv import Trigger
from dispatch_timing import LIMITS, compare_interval
from evidence import free_port
from handler_timing import parse_witness
from qualify import call
from qualify_handlers import ARM, PROBE, WITNESS, verify_ledger, wait_until
from scoped_gate import GATEWAY, Queries, digest, save
from workload_process import mapped_files

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=False)
bundle = Path("/bundle")
archive = Path("/archives/companion.zip")
agent = Path("/core/roskva-agent")
container = Path(sys.prefix)/"lib/rclcpp_components/component_container"
stock = Path(sys.prefix)/"lib/librclcpp.so"
provider = bundle/"lib/librclcpp.so"
fixture = Path("/wheel/lib/libwheel_components.so")
instance = "secure-cpp-" + secrets.token_hex(8)
scope = "direct-" + instance
boundary = "ros2.executor.dispatch"
env = dict(os.environ, ROSKVA_PORT=str(free_port()), ROSKVA_TOKEN=secrets.token_hex(32),
           ROSKVA_SCOPE=scope, ROSKVA_INSTANCE=instance, ROSKVA_SAMPLE_RATE="1", OTEL_EXPORTER_OTLP_ENDPOINT=GATEWAY)
inputs = {str(path): digest(path) for path in (archive, agent, container, stock, provider, fixture, Path("/archives/core.zip"))}
with ZipFile(archive) as z:
    profile = json.loads(z.read("profile.json"))["runtime"]
from launch_profile import host_profile
from client_rtt import check_client_round_trips
from rclpy.clock import Clock, ClockType
from rclpy.qos import QoSProfile
from rclpy.service_introspection import ServiceIntrospectionState
from rclpy.utilities import get_rmw_implementation_identifier
assert profile["host"] == host_profile() and profile["provider"] == digest(provider)
assert os.environ["ROS_SECURITY_ENABLE"]=="true" and os.environ["ROS_SECURITY_STRATEGY"]=="Enforce"
assert get_rmw_implementation_identifier()==profile["rmw"]=="rmw_cyclonedds_cpp"
save(out/"inputs.json", {"sha256":inputs, "scope":scope, "instance":instance, "gateway":GATEWAY, "domain":os.environ["ROS_DOMAIN_ID"]})
checks = Queries(out/"queries")

def start(stack, name, argv):
    log = stack.enter_context((out/(name+".log")).open("w"))
    proc = subprocess.Popen(argv, cwd="/core", env=env, stdout=log, stderr=log)
    def stop():
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
    stack.callback(stop)
    return proc

def loki_row(data, body, logger):
    found = [(r["stream"], v[1]) for r in data["data"]["result"] for v in r["values"]]
    assert any(msg == body and labels.get("ros2_logger") == logger for labels,msg in found)

def confirm_client_event_path(node, client):
    """Keep the real introspection writer; prove a request reached the observer before scoring."""
    def unexpected_response(_request, _response):
        raise AssertionError("the warm-up service must never execute")

    # Register a real service while the component is still unloaded. No executor spins this
    # temporary server. These request-only events cannot create an RTT or a wheel dispatch.
    warm_server = node.create_service(Trigger, PROBE, unexpected_response)
    futures = []
    record = {"request_times_ns": [], "completed_replies": 0, "confirmed": False}
    seen = "service " + PROBE + ": service_client_events_seen"
    try:
        wait_until(client.service_is_ready, "temporary warm-up service")
        wait_until(lambda: node.count_subscribers(PROBE+"/_service_event")==1, "observer graph reader")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            record["request_times_ns"].append(time.time_ns())
            futures.append(client.call_async(Trigger.Request()))
            try:
                wait_until(lambda: seen in (out/"observer.log").read_text(), "actual request metadata", seconds=1)
            except TimeoutError:
                continue
            record["confirmed"] = True
            break
    finally:
        record["completed_replies"] = sum(future.done() for future in futures)
        for future in futures:
            client.remove_pending_request(future)
        node.destroy_service(warm_server)
        save(out/"client-path-preflight.json", record)
    assert record["confirmed"] and record["completed_replies"] == 0
    wait_until(lambda: not client.service_is_ready(), "warm-up service withdrawn before stock load")

def run():
    query_start = time.time_ns()
    calls = Counter()
    with ExitStack() as stack:
        start(stack,"agent",[agent,"serve"])
        start(stack,"observer",[sys.executable,"-m","observer","--interval","0.3","--service",PROBE+"=std_srvs/srv/Trigger","--unix-service",PROBE,"--ros-args","--enclave","/live/observer"])
        wheel = start(stack,"wheel",[sys.executable,bundle/"launch_profile.py","run","--strict","--",
                                     "--executor-type","single-threaded","--ros-args","--enclave","/live/wheel","-r","__node:=secure_wheel_cpp"])
        rclpy.init(args=["--ros-args","--enclave","/live/driver"])
        stack.callback(rclpy.try_shutdown)
        node = rclpy.create_node("secure_cpp_referee",start_parameter_services=False)
        stack.callback(node.destroy_node)
        loader = node.create_client(LoadNode,"/secure_wheel_cpp/_container/load_node")
        assert loader.wait_for_service(timeout_sec=15)
        selector = '{service_name="roskva-agent",ros2_scope='+json.dumps(scope)+'}'
        marker = "debian-cpp-ready-" + instance
        def ready(data):
            try:
                loki_row(data,marker,node.get_name())
            except AssertionError:
                node.get_logger().warning(marker)
                raise
        checks.require("rosout-ready","loki/loki/api/v1/query_range",{"query":selector+" |= "+json.dumps(marker),"start":query_start},ready)
        clients = {name:node.create_client(Trigger,name) for name in (ARM, PROBE, WITNESS)}
        # Keep the borrowed clock alive for the whole lifetime of the introspected client.
        clock = Clock(clock_type=ClockType.SYSTEM_TIME)
        clients[PROBE].configure_introspection(clock,QoSProfile(depth=16),ServiceIntrospectionState.METADATA)
        confirm_client_event_path(node, clients[PROBE])
        request=LoadNode.Request(package_name="roskva_wheel_components",plugin_name="wheel::BoundaryProbe")
        loaded=call(node,loader,request)
        assert loaded.success
        maps=mapped_files(wheel.pid)
        for path in (provider,fixture,container):
            assert path.resolve() in maps
        assert stock.resolve() not in maps
        call_windows=[]
        def trigger(name):
            begin=time.time_ns()
            response=call(node,clients[name],Trigger.Request())
            if name==PROBE:
                call_windows.append({"begin_ns":begin,"end_ns":time.time_ns(),"reply":response.message})
            calls[name]+=1
            return response.message
        verify_ledger(trigger(WITNESS),wheel.pid,0)
        assert trigger(ARM) == "armed"
        replies=[trigger(PROBE) for _ in range(6)]
        assert replies == list(map(str,range(1,7)))
        def status():
            raw=subprocess.check_output([agent,"status"],env=env,timeout=5)
            snap=json.loads(raw)
            assert set(snap["export_origins"].values()) == {GATEWAY}
            return snap
        def timers_finished():
            return any(row["counts"]["timer"] == 6 for row in status()["callbacks"])
        wait_until(timers_finished,"six live timer completions")
        witness=trigger(WITNESS)
        verify_ledger(witness,wheel.pid,6)
        save(out/"witness.json",dict(raw=witness,pid=wheel.pid,replies=replies,driver_calls=dict(calls),call_windows=call_windows,
                                     fixture=str(fixture),container=str(container),provider=str(provider)))
        expected={"timer":6,"service":sum(calls.values())+1}
        final={}
        def received():
            snap=status()
            rows=[row for row in snap["callbacks"] if row["runtime"]=="rclcpp" and row["process"].startswith(str(wheel.pid)+"-")]
            if len(rows)!=1 or any(rows[0]["counts"].get(k)!=v for k,v in expected.items()):
                return False
            assert all(d["queue_dropped_items"]==d["unconfirmed_items"]==d["rejected_items"]==0 for d in snap["export"].values())
            final.update(process=rows[0]["process"],counts=expected)
            save(out/"status.json",snap)
            return True
        wait_until(received,"target-only bounded callback counts")
        def counts(data):
            points=data["data"]["result"]
            assert len(points)==2
            labels={r["metric"]["ros2_kind"]:int(r["value"][1]) for r in points}
            assert labels==expected
            assert all(r["metric"]["ros2_boundary"]==boundary and r["metric"]["ros2_runtime"]=="rclcpp" for r in points)
        prom='ros2_callback_duration_count{ros2_scope='+json.dumps(scope)+',instance='+json.dumps(instance)+'}'
        checks.require("mimir-live-counts","mimir/api/v1/query",{"query":prom},counts)
        cpp_message="Instantiate class: rclcpp_components::NodeFactoryTemplate<wheel::BoundaryProbe>"
        checks.require("cpp-component-log","loki/loki/api/v1/query_range",{"query":selector+" |= "+json.dumps(cpp_message),"start":query_start},
                       lambda data:loki_row(data,cpp_message,"secure_wheel_cpp"))
        ledger=parse_witness(witness)
        limits=json.loads(LIMITS.read_bytes())
        selected={}
        for kind in ("timer","service"):
            condition=('resource.ros2.scope = '+json.dumps(scope)+' && resource.service.instance.id = '+json.dumps(instance)
                       +' && name = '+json.dumps(boundary)+' && span.ros2.runtime = "rclcpp" && span.ros2.kind = '+json.dumps(kind)
                       +' && span.ros2.process.instance = '+json.dumps(final["process"])+' && span.ros2.invocation != ""')
            if kind=="service":
                condition+=' && span.ros2.entity = "/wheel/probe_service"'
            def trace_rows(data):
                rows=[]
                for trace in data.get("traces",[]):
                    span,=trace["spanSet"]["spans"]
                    assert trace["rootTraceName"]==span["name"]==boundary
                    attrs={pair["key"]:pair["value"].get("stringValue") for pair in span["attributes"]}
                    invocation=attrs["ros2.invocation"]
                    assert int(invocation)>0
                    begin=int(span["startTimeUnixNano"])
                    rows.append({"trace_id":trace["traceID"].zfill(32),"span_id":span["spanID"].zfill(16),"ros2.invocation":invocation,
                                 "start":begin,"end":begin+int(span["durationNanos"])})
                assert len(rows)==6 and len({row["trace_id"] for row in rows})==len({row["span_id"] for row in rows})==6
                assert len({row["ros2.invocation"] for row in rows}) == 6
                rows.sort(key=lambda row:row["start"])
                _,calibration,independent=ledger[kind]
                for row,w in zip(rows,independent,strict=True):
                    bounds=compare_interval(w,row,calibration["steady_resolution_ns"],calibration["system_resolution_ns"],limits["max_clock_uncertainty_ns"])
                    errors=bounds["absolute_error_bounds_ns"]
                    assert set(errors)=={"start","end","duration"}
                    assert all(high<=limits["max_error_ns"] for _,high in errors.values()), errors
                    row["absolute_error_bounds_ns"]=errors
                selected[kind]=rows
            checks.require("tempo-live-"+kind,"tempo/api/search",{"q":"{"+condition+"}","start":query_start//10**9-2,
                           "end":time.time_ns()//10**9+3,"limit":100},trace_rows)
        client_traces=check_client_round_trips(checks,scope,instance,PROBE,call_windows)
        assert inputs=={path:digest(Path(path)) for path in inputs}
        return {"verdict":"pass","transport":"live agent to pinned Collector; no replay","profile":profile,"agent_instance":instance,
                **final,"client_round_trips":client_traces,"scope":scope,"target_service_calls":6,"traces":selected,"cpp_rosout":cpp_message,"files_unchanged":True}
save(out/"receipt.json",run())
