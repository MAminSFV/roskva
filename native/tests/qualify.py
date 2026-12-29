# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run an isolated composed wheel → provider → Rust agent → OTLP trace exercise."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import tempfile
import time
import sys
import xml.etree.ElementTree as ET

import rclpy
from ament_index_python.packages import get_package_prefix
from composition_interfaces.srv import LoadNode
from rcl_interfaces.msg import Parameter, ParameterValue, ParameterType
from std_srvs.srv import SetBool, Trigger
from rclpy.utilities import get_rmw_implementation_identifier

from evidence import Evidence, collector, free_port, start
from dispatch_timing import LIMITS as TIMING_LIMITS, compare as compare_dispatch_timing
from workload_process import dispatch_source, mapped_files, workload_pid
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launch_profile import ACTIVATION, glibc_interpreter, host_profile, preload_command, require_activation


def call(node, client, request, allow_waiting=False):
    if not client.wait_for_service(timeout_sec=30):
        raise RuntimeError(f"ROS service unavailable: {client.srv_name}")
    future = client.call_async(request)
    rclpy.spin_until_future_complete(node, future, timeout_sec=5)
    if not future.done():
        raise TimeoutError(client.srv_name)
    result = future.result()
    if not result.success and not (allow_waiting and result.message == "waiting for a reader"):
        raise RuntimeError(str(result))
    return result


def tick_spans(evidence):
    return [s for s in evidence.snapshot() if s.get("ros2.entity") == "/wheel/ticks"]


def await_count(evidence, count):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        spans = tick_spans(evidence)
        if len(spans) >= count:
            return
        time.sleep(0.1)
    raise AssertionError(f"expected {count} OTLP tick dispatches, saw {len(tick_spans(evidence))}")


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def run(agent, executor, output, stock, provider, delivery, bundle=None, ordinary=False, glibc_preload=False):
    if os.getenv("ROS_DISTRO") != "lyrical":
        raise RuntimeError("Run in an activated Lyrical runtime")
    prefix = Path(get_package_prefix("rclcpp_components"))
    executable = "component_container.exe" if os.name == "nt" else "component_container"
    container = prefix / "lib" / "rclcpp_components" / executable
    fixture = Path(get_package_prefix("roskva_wheel_components"))
    libraries = [p for p in fixture.rglob("*wheel_components*")
                 if p.is_file() and p.suffix in (".so", ".dylib", ".dll")]
    if len(libraries) != 1:
        raise RuntimeError(f"Expected one installed wheel component library, found {libraries}")
    paths = {"container": container, "fixture": libraries[0], "stock": stock, "provider": provider}
    hashes = {role: digest(path) for role, path in paths.items()}
    loader_hash = digest(glibc_interpreter()) if glibc_preload else None
    if bundle:
        runtime = json.loads((bundle / "profile.json").read_text())["runtime"]
        require_activation(runtime)
        loader_hash = runtime.get("glibc_preload_sha256")
    # Freeze the clock and error budgets before the workload is created.
    limits_bytes = TIMING_LIMITS.read_bytes()
    timing_limits = json.loads(limits_bytes)
    manifest = output.with_name(output.stem + ".manifest.json")
    manifest.write_text(json.dumps({
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "host": host_profile(), "rmw": get_rmw_implementation_identifier(),
        "executor": executor, "delivery": delivery, "ordinary": ordinary, "sample_rate": 1,
        "agent_sha256": digest(Path(shutil.which(agent) or agent)), "hashes": hashes,
        "timing_limits": timing_limits, "limits_sha256": hashlib.sha256(limits_bytes).hexdigest(),
        **({"glibc_preload_sha256": loader_hash} if loader_hash else {})
    }, indent=2) + "\n")
    intra = delivery == "intra"
    intra_text = "true" if intra else "false"
    with ExitStack() as stack:
        evidence = Evidence(entity=None)
        env = {key: value for key, value in os.environ.items() if not key.startswith("OTEL_")}
        env.update(ROSKVA_TOKEN=secrets.token_hex(24), ROSKVA_PORT=str(free_port()),
                   OTEL_EXPORTER_OTLP_ENDPOINT=collector(stack, evidence))
        private = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        loaded_report = private / "loaded-runtime"
        env["ROSKVA_SAMPLE_RATE"] = "1"
        env["ROSKVA_NATIVE_REPORT"] = str(loaded_report)
        start(stack, [agent], env)
        launch = [str(container)] if bundle is None else [
            sys.executable, str(bundle / "launch_profile.py"), "run", "--strict", "--"]
        if glibc_preload:
            launch = preload_command(container, provider, loader_hash)
        workload = start(stack, [*launch, "--executor-type", executor,
                      "--ros-args", "-r", "__node:=wheel_container"], env)
        active_pid = workload_pid(stack, workload, container, bundle is not None)
        if not intra:
            source_env = env.copy()
            source_env.pop("ROSKVA_NATIVE_REPORT")
            source_env.pop("ROSKVA_TOKEN")
            source = start(stack, [str(container), "--ros-args", "-r",
                                   "__node:=wheel_source_container"], source_env)
            assert source.pid != workload.pid
        rclpy.init()
        stack.callback(rclpy.try_shutdown)
        node = rclpy.create_node("qualify_wheel")
        stack.callback(node.destroy_node)
        for plugin in ("wheel::Controller", "wheel::Source"):
            name = "wheel_source_container" if (not intra and plugin == "wheel::Source") else "wheel_container"
            loader = node.create_client(LoadNode, f"/{name}/_container/load_node")
            req = LoadNode.Request()
            req.package_name = "roskva_wheel_components"
            req.plugin_name = plugin
            req.extra_arguments = [Parameter(name="use_intra_process_comms",
                value=ParameterValue(type=ParameterType.PARAMETER_BOOL, bool_value=intra))]
            call(node, loader, req)

        step = node.create_client(Trigger, "/wheel/step")
        state = node.create_client(Trigger, "/wheel/state")
        gate = node.create_client(SetBool, "/wheel/enable_callback")
        for i in range(1, 6):
            # Discovery may still be in progress across processes. Source returns before publishing.
            deadline = time.monotonic() + 15
            while True:
                result = call(node, step, Trigger.Request(), allow_waiting=True)
                if result.success:
                    assert result.message == str(i)
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError(result.message)
                time.sleep(0.05)
            deadline = time.monotonic() + 5
            while True:
                witness = call(node, state, Trigger.Request()).message
                if f"received={i} last={i} intra={intra_text} dispatches={i} " in witness:
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError(witness)
                time.sleep(0.02)
        if not ordinary:
            await_count(evidence, 5)
        call(node, gate, SetBool.Request(data=False))
        assert call(node, step, Trigger.Request()).message == "6"
        if not ordinary:
            await_count(evidence, 6)
        deadline = time.monotonic() + 5
        while True:
            witness = call(node, state, Trigger.Request()).message
            if (f"received=5 last=5 intra={intra_text} dispatches=6 " in witness and
                    int(witness.rsplit("timer_calls=", 1)[1]) > 0):
                break
            if time.monotonic() >= deadline:
                raise AssertionError(witness)
            time.sleep(0.05)
        if ordinary:
            paths_mapped = mapped_files(active_pid)
            assert any(p.exists() and stock.samefile(p) for p in paths_mapped), "stock rclcpp was not loaded"
            assert not any(p.exists() and provider.samefile(p) for p in paths_mapped), "provider still loaded"
            assert not loaded_report.exists() and not evidence.snapshot()
            assert hashes == {role: digest(path) for role, path in paths.items()}
            output.write_text(json.dumps({"ordinary_launch": True, "host": host_profile(), "hashes": hashes,
                "stock_mapping_verified": True, "provider_absent": True, "witness": witness}, indent=2))
            print(f"Ordinary stock launch passed; saved {output}")
            return
        spans = tick_spans(evidence)
        assert len(spans) == 6 and len({s["ros2.invocation"] for s in spans}) == 6, spans
        assert len({s["ros2.process.instance"] for s in spans}) == 1, spans
        assert len({s["ros2.entity.instance"] for s in spans}) == 1, spans
        for span in spans:
            assert span["name"] == "ros2.executor.dispatch"
            assert span["ros2.kind"] == "subscription" and span["ros2.delivery"] == delivery
            assert span["ros2.runtime"] == "rclcpp" and span["end"] >= span["start"] > 0
        captured = evidence.snapshot()
        services = [s for s in captured if s.get("ros2.kind") == "service" and s.get("ros2.entity") == "/wheel/state"]
        timers = [s for s in captured if s.get("ros2.kind") == "timer"]
        assert services and timers, "missing service or timer dispatch"
        source = dispatch_source([*spans, *services, *timers], active_pid)
        assert int(witness.rsplit("timer_calls=", 1)[1]) > 0, witness
        fields = dict(field.split("=", 1) for field in witness.split())
        lower_bounds = {"callable_body_ns": int(fields["body_ns"]),
                        "skipped_handler_ns": int(fields["skipped_handler_ns"])}
        # Serial wheel steps fix the order. Both durations use steady-clock in the
        # same process. Only a lower bound is available at these two independent sites.
        floors_verified = all(measured >= floor and span["end"] - span["start"] >= measured
                              for span, measured, floor in [
                                  (spans[2], lower_bounds["callable_body_ns"], 12_000_000),
                                  (spans[5], lower_bounds["skipped_handler_ns"], 6_000_000)])
        deadline = time.monotonic() + 10
        while evidence.count() < 6 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert evidence.count() == len(spans), "callback histogram and dispatch span counts disagree"
        pid, loaded = loaded_report.read_text(encoding="utf8").split("\n", 1)
        if int(pid) != active_pid or not Path(loaded).samefile(provider):
            raise RuntimeError("the actual loaded rclcpp does not match the requested provider")
        if loader_hash:
            maps = mapped_files(active_pid)
            for expected_path in (container, provider, libraries[0], glibc_interpreter()):
                assert expected_path.resolve() in maps, f"missing mapped file {expected_path}"
            assert stock.resolve() not in maps
    package_xml = Path(get_package_prefix("rclcpp")) / "share/rclcpp/package.xml"
    runtime_profile = {"host": host_profile(), "rmw": get_rmw_implementation_identifier(),
                       "activation": ACTIVATION,
                       "rclcpp": ET.parse(package_xml).findtext("version"),
                       "container": hashes["container"], "stock": hashes["stock"], "provider": hashes["provider"]}
    if loader_hash:
        runtime_profile["glibc_preload_sha256"] = loader_hash
    assert hashes == {role: digest(path) for role, path in paths.items()}
    outer_timing = compare_dispatch_timing(witness, spans, delivery, timing_limits)
    outer_timing["limits_sha256"] = hashlib.sha256(limits_bytes).hexdigest()
    if not floors_verified:
        outer_timing["failures"].append("controlled inner interval or its containment failed")
        outer_timing["verdict"] = "fail"
    output.write_text(json.dumps({"os": platform.platform(), "cpu": platform.machine(),
        "runtime_profile": runtime_profile, "executor": executor, "delivery": delivery, "hashes": hashes,
        "loaded_provider_verified": True, "unchanged_hashes_verified": True, "dispatch_source": source,
        "witness": witness, "spans": spans, "histogram_count": evidence.count(), "duration_lower_bounds": lower_bounds,
        "timer_sample": timers[0], "service_sample": services[0], "outer_timing": outer_timing,
        "run_manifest": manifest.name}, indent=2))
    if outer_timing["verdict"] != "pass":
        raise RuntimeError(f"outer dispatch timing {outer_timing['verdict']}; see {output}")
    print(f"Composed delivery smoke passed; saved {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", default=shutil.which("roskva-agent"))
    parser.add_argument("--executor", choices=("single-threaded", "multi-threaded"),
                        default="single-threaded")
    parser.add_argument("--delivery", choices=("intra", "rmw"), default="intra")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--bundle", type=Path, help="exercise the extracted prebuilt launcher in a stock environment")
    mode.add_argument("--ordinary", action="store_true", help="verify stock behavior and module mapping")
    mode.add_argument("--glibc-preload", action="store_true", help="qualify one-exec glibc preload on Linux AArch64 or x86-64")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--stock-runtime", required=True, type=Path, help="original stock rclcpp shared library")
    parser.add_argument("--provider", required=True, type=Path, help="private instrumented rclcpp shared library")
    args = parser.parse_args()
    if not args.agent:
        parser.error("provide --agent or put roskva-agent on PATH")
    run(args.agent, args.executor, args.output, args.stock_runtime, args.provider, args.delivery,
        args.bundle, args.ordinary, args.glibc_preload)
