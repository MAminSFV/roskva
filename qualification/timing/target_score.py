# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Audit a frozen Linux V5 matrix from wheel, OS counters, fault phases and original OTLP."""
import argparse
import base64
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
import json
import math
from pathlib import Path

from google.protobuf.message import DecodeError

from bench import DEFAULT_TOLERANCE_NS, score
from callable_audit import invocation_durations
from gateway_usage import COUNTERS, bracket, digest, save, summarize

FIXTURES = ("wheel.py", "bench.py", "gateway_usage.py", "saturation.py", "target_score.py",
            "callable_probe.py", "callable_audit.py", "target_campaign.py")
TIMER_LABELS = {"ros2.boundary": "ros2.callback.invoke", "ros2.kind": "timer", "ros2.runtime": "rclpy"}

MODES=("off","graph","selected","callback")
REGIMES=("healthy","saturated","outage")
ROLES=("wheel","agent","observer","gateway")
REGIME_BUDGETS=("recovery_ms","p99_callback_us","p99_release_to_finish_us","capture_peak_rss_increase_bytes",
                "upstream_body_bytes","all_attempt_body_bytes")


def numeric(value):
    return type(value) in (int,float) and math.isfinite(value) and value>=0


def require(condition,message):
    if not condition:
        raise ValueError(message)


def validate(plan,limits):
    require(plan["classification"] in ("vm-control","representative-target"),"specify the target classification")
    for k in ("target","hardware","scheduler_load","rmw","topology"):
        require(isinstance(plan[k],str) and bool(plan[k].strip()),f"missing {k}")
    require(isinstance(plan["interfaces"],list) and len(set(plan["interfaces"]))==len(plan["interfaces"])
            and all(isinstance(n,str) and n and "/" not in n for n in plan["interfaces"]) and plan["interfaces"],"invalid interface list")
    for k,lo,hi in (("repetitions",1,100),("domain",0,230),("sample_ms",10,250),
                    ("max_sample_gap_ms",plan["sample_ms"],500),("fault_delay_ms",100,1500),
                    ("outage_ms",500,3000),("export_drain_ms",500,15000)):
        require(type(plan[k]) is int and lo<=plan[k]<=hi,f"invalid {k}")
    require(plan["fault_delay_ms"]+max(plan["outage_ms"],(limits["periods"]+12)//25*100)+500 < limits["periods"]*10,
            "fault and recovery tail must fit inside the frozen release grid")
    budgets=plan.get("budgets")
    if budgets is None:
        return
    require(set(budgets)=={"cpu_percent_one_core","peak_rss_bytes","interfaces",*REGIME_BUDGETS},"incomplete budget file")
    for key in ("cpu_percent_one_core","peak_rss_bytes"):
        require(set(budgets[key])==set(ROLES) and all(numeric(v) for v in budgets[key].values()),f"declare every {key}")
    require(set(budgets["interfaces"])==set(plan["interfaces"]),"budget every observed interface")
    for limits_by_direction in budgets["interfaces"].values():
        require(set(limits_by_direction)==set(COUNTERS) and all(numeric(v) for v in limits_by_direction.values()),"declare all interface maxima")
    require(all(numeric(budgets[k]) for k in REGIME_BUDGETS),"invalid target maxima")


def parse(path):
    return json.loads(path.read_bytes())


def read_lines(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def resources(rows,witness,plan,limits,case,after):
    expected={"wheel","agent","gateway"}
    if case["mode"] in ("graph","selected"):
        expected.add("observer")
    require(set(case["pids"])==expected and set(case["exe_before"])==expected and after==case["exe_before"],"role identity or executable changed")
    require(all(row["begin_ns"]<=row["end_ns"] and set(row["roles"])==expected and not row["errors"] for row in rows),"missing process sample")
    require(all(0<=b["begin_ns"]-a["end_ns"] and b["end_ns"]-a["begin_ns"]<=plan["max_sample_gap_ms"]*1e6
                for a,b in zip(rows,rows[1:])),"invalid process sample cadence")
    window=bracket(rows,witness,limits)
    measured={}
    for role in expected:
        flat=[{"begin_ns":r["begin_ns"],"end_ns":r["end_ns"],"process":r["roles"][role],"interfaces":r["interfaces"],"errors":[]} for r in rows]
        for r in flat:
            proc=r["process"]
            require(proc["cpu_units_per_second"]>0 and all(type(proc[k]) is int and proc[k]>=0
                    for k in ("cpu_user","cpu_system","rss_bytes","peak_rss_bytes")),"invalid process counters")
            require(set(r["interfaces"])==set(plan["interfaces"]) and all(v[k]>=0 for v in r["interfaces"].values() for k in COUNTERS),"invalid interface counters")
        _,invalid=summarize(flat,plan["interfaces"])
        require(not invalid,str(invalid))
        selected=flat[window["first_sample_index"]:window["last_sample_index"]+1]
        data,invalid=summarize(selected,plan["interfaces"])
        require(not invalid,str(invalid))
        measured[role]={"cpu_percent_one_core":data["gateway_cpu_percent_one_core"],
                        # /proc/stat RSS and /proc/status VmHWM are read separately. Preserve both and
                        # charge the greater value, including a kernel high-water mark from before the grid.
                        "peak_rss_bytes":max(max(r["process"]["peak_rss_bytes"],r["process"]["rss_bytes"]) for r in selected),
                        "sampled_peak_rss_bytes":data["gateway_sampled_peak_rss_bytes"]}
    return {"window":window,"roles":measured,"interfaces":data["interfaces"]}


def attrs(row):
    return {a.key:a.value.string_value for a in row.attributes}


@dataclass(frozen=True)
class Schedule:
    delay_ns: int
    finish_ns: int
    deadline_ns: int
    missed: bool

    @classmethod
    def decode(cls, span):
        def field(name, kind):
            values = [a.value for a in span.attributes if a.key == "ros2.timer." + name]
            require(len(values) == 1 and values[0].WhichOneof("value") == kind,
                    f"expected a single typed timer field {name}")
            return getattr(values[0], kind)
        return cls(field("start_delay_ns", "int_value"), field("release_to_finish_ns", "int_value"),
                   field("deadline_ns", "int_value"), field("deadline_missed", "bool_value"))


@dataclass(frozen=True)
class TimerSpan:
    invocation: int
    process: str
    entity: str
    start_ns: int
    end_ns: int
    receipt_ns: int
    schedule: Schedule | None = None


def timer_deadlines(spans, metrics, witness, edges, budget_ns, histograms):
    """Join sparse exports by invocation ID against the validated monotonic entry and return."""
    rows = witness["rows"] + witness["outside_window_rows"]
    delay_errors, finish_errors = [], []
    for span in spans:
        i = span.invocation - 1
        due = rows[i][0]
        entry, returned = edges[2*i][1], edges[2*i+1][1]
        schedule = span.schedule
        require(schedule and schedule.delay_ns >= 0 and schedule.deadline_ns == budget_ns,
                "missing timer schedule or wrong declared deadline")
        require(schedule.finish_ns == schedule.delay_ns + span.end_ns - span.start_ns,
                "release-to-finish does not include delay and duration")
        delay_errors.append(abs(schedule.delay_ns - (entry - due)))
        finish_errors.append(abs(schedule.finish_ns - (returned - due)))
        require(max(delay_errors[-1], finish_errors[-1]) <= DEFAULT_TOLERANCE_NS,
                "exported timer schedule differs from callable witness")
        require(schedule.missed == (schedule.finish_ns > budget_ns) == (returned - due > budget_ns),
                "timer deadline classification disagrees with schedule or callable witness")

    def series(name):
        return [(stamp, value) for key, _, value, stamp, _ in metrics if key == "ros2.timer.deadline_" + name]

    checks_series, misses_series = series("checks"), series("misses")
    require(checks_series and checks_series == [(row[0], row[1]) for row in histograms]
            and len(checks_series) == len(misses_series), "deadline counter coverage differs from histogram")
    checks = misses = 0
    for (stamp, checked), (miss_stamp, missed) in zip(checks_series, misses_series):
        require(stamp == miss_stamp and 0 <= missed - misses <= checked - checks,
                "inconsistent cumulative deadline counter")
        checks, misses = checked, missed
    require(len(spans) <= checks <= len(rows), "deadline checks disagree with invocation count")
    # Some admitted callbacks lose their spans in an outage. Bound their
    # possible contribution using the independently observed late returns.
    late = sum(edges[2*i+1][1] - row[0] > budget_ns for i, row in enumerate(rows))
    delivered_late = sum(s.schedule.missed for s in spans)
    require(max(delivered_late, late - (len(rows) - checks)) <= misses <=
            min(late, delivered_late + checks - len(spans)), "deadline miss counter disagrees with witness")
    return dict(checks=checks, misses=misses, process=spans[0].process if spans else None,
                matched=len(spans), witnessed_misses=late, deadline_ns=budget_ns,
                max_start_delay_error_ns=max(delay_errors, default=None),
                max_release_to_finish_error_ns=max(finish_errors, default=None))


def timer_durations(spans, witness, callable_ns=None):
    # This serial fixture increments invocation once per entry, including the final guard.
    # Using the ID preserves alignment when admission pressure or export loss drops a span.
    rows = witness["rows"] + witness["outside_window_rows"]
    if callable_ns is not None:
        require(len(callable_ns) == len(rows), "missing invocation durations")
    require(len({(s.process, s.entity) for s in spans}) <= 1, "mixed timer identities")
    require(len({s.invocation for s in spans}) == len(spans), "duplicate timer invocation")
    errors = []
    outliers = []
    for span in sorted(spans, key=lambda s: s.invocation):
        require(1 <= span.invocation <= len(rows), "timer invocation has no workload witness")
        due, start, end = rows[span.invocation - 1]
        require(end >= start and span.end_ns >= span.start_ns > 0, "invalid timer timestamps")
        measured = span.end_ns - span.start_ns
        # Schemas 1 and 2 retained only the in-body clock readings.
        reference = end - start if callable_ns is None else callable_ns[span.invocation - 1]
        difference = measured - reference
        errors.append(abs(difference))
        if abs(difference) > DEFAULT_TOLERANCE_NS:
            outliers.append({"invocation": span.invocation, "dispatch_due_ns": due,
                             "witness_duration_ns": reference, "otlp_duration_ns": measured,
                             "otlp_minus_witness_ns": difference})
    return {"duration_tolerance_ns": DEFAULT_TOLERANCE_NS, "witnessed": len(rows),
            "matched": len(spans), "missing": len(rows) - len(spans),
            "max_error_ns": max(errors, default=None), "outliers": outliers}


def signals(packets,case,*,current=False):
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest,ExportLogsServiceResponse
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest,ExportMetricsServiceResponse
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest,ExportTraceServiceResponse
    metrics=[]; spans=[]; logs=[]; histograms=[]
    for packet in packets:
        body=base64.b64decode(packet["protobuf_base64"],validate=True)
        receipt=packet["ended_ns"]
        require(packet["began_ns"]<=receipt,"invalid relay request clock")
        packet["size"]=len(body)
        if packet["status"]!=200:
            require(packet["status"]==503 and packet["injected"],"unexpected upstream refusal")
            continue
        require(not packet["injected"],"invalid injected success")
        if current:
            require(packet["content_type"] == "application/x-protobuf", "invalid gateway media type")
        route=packet["path"]
        def identity(resource):
            values=attrs(resource)
            require(values.get("ros2.scope")==values.get("service.instance.id")==case["scope"],"mixed case resources")
        if route=="/v1/metrics":
            ack=ExportMetricsServiceResponse
            for res in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                identity(res.resource)
                for scope in res.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.callback.duration":
                            require(metric.WhichOneof("data") == "histogram" and metric.unit == "s"
                                    and metric.histogram.aggregation_temporality == 2, "unexpected callback histogram")
                            for point in metric.histogram.data_points:
                                require(attrs(point) == TIMER_LABELS, "unexpected callback histogram labels")
                                require(point.HasField("sum") and numeric(point.sum), "invalid timer histogram sum")
                                bounds = tuple(point.explicit_bounds)
                                buckets = tuple(point.bucket_counts)
                                require(bounds and all(math.isfinite(b) for b in bounds)
                                        and all(a < b for a, b in zip(bounds, bounds[1:]))
                                        and len(buckets) == len(bounds) + 1 and sum(buckets) == point.count,
                                        "invalid callback histogram buckets")
                                histograms.append((point.time_unix_nano, point.count, point.sum, bounds, buckets))
                        if current and metric.name in ("ros2.timer.deadline_checks", "ros2.timer.deadline_misses"):
                            require(metric.WhichOneof("data") == "sum" and metric.sum.is_monotonic
                                    and metric.sum.aggregation_temporality == 2 and len(metric.sum.data_points) == 1,
                                    "invalid deadline counter")
                            point = metric.sum.data_points[0]
                            require(attrs(point) == TIMER_LABELS and point.WhichOneof("value") == "as_int",
                                    "unexpected timer counter labels or value")
                            metrics.append((metric.name, attrs(point), point.as_int, point.time_unix_nano, receipt))
                        if metric.name in ("ros2.collection.events","ros2.graph.nodes","ros2.topic.observed.messages"):
                            for p in getattr(metric,metric.WhichOneof("data")).data_points:
                                metrics.append((metric.name,attrs(p),p.as_int,p.time_unix_nano,receipt))
        elif route=="/v1/traces":
            ack=ExportTraceServiceResponse
            for res in ExportTraceServiceRequest.FromString(body).resource_spans:
                identity(res.resource)
                for scope in res.scope_spans:
                    for span in scope.spans:
                        a=attrs(span)
                        require(span.name=="ros2.callback.invoke" and a.get("ros2.runtime")=="rclpy" and a.get("ros2.kind")=="timer"
                                and a.get("ros2.process.instance","").startswith(str(case["pids"]["wheel"])+"-"),"unexpected callback source")
                        require(a.get("ros2.outcome") == "ok" and a.get("ros2.boundary") == span.name
                                and a.get("ros2.entity"), "unexpected timer outcome, boundary or entity")
                        spans.append(TimerSpan(int(a["ros2.invocation"]), a["ros2.process.instance"], a["ros2.entity"],
                                               span.start_time_unix_nano, span.end_time_unix_nano, receipt,
                                               Schedule.decode(span) if current else None))
        elif route=="/v1/logs":
            ack=ExportLogsServiceResponse
            for res in ExportLogsServiceRequest.FromString(body).resource_logs:
                identity(res.resource)
                for scope in res.scope_logs:
                    for log in scope.log_records:
                        logs.append((log.body.string_value,attrs(log),receipt))
        else:
            raise ValueError("unexpected OTLP route")
        response=ack.FromString(base64.b64decode(packet["response_base64"],validate=True))
        require(not any(getattr(response.partial_success,k,0) for k in ("rejected_spans","rejected_data_points","rejected_log_records")),"partial upstream refusal")
    return metrics,spans,logs,histograms


def condition(directory,witness,case,limits,callable_ns=None,edges=None):
    mode,regime=case["mode"],case["regime"]
    phases=parse(directory/"phases.json")
    packets=read_lines(directory/"otlp.ndjson")
    metrics,spans,logs,histograms=signals(packets,case,current=edges is not None)
    health=Counter()
    graph=[]; topic=[]
    for name,labels,value,stamp,receipt in metrics:
        if name=="ros2.collection.events":
            reason=labels["reason"]
            health[reason]=max(health[reason],value)
        elif name=="ros2.graph.nodes" and value>=1:
            graph.append((stamp,receipt))
        elif name=="ros2.topic.observed.messages" and labels.get("ros2.topic")=="/timing/ticks":
            topic.append((value,stamp,receipt))
    begin=witness["first_release_ns"]
    end=begin+limits["periods"]*witness["period_ns"]
    during=[p for p in packets if begin<=p["began_ns"]<end]
    result={"all_attempt_body_bytes":sum(p["size"] for p in during),
            "upstream_body_bytes":sum(p["size"] for p in during if not p["injected"]),
            "requests":dict(Counter(f"{p['path']}:{p['status']}" for p in during)),
            "observed_topic_count":max((v for v,_,_ in topic),default=0),"accepted_timer_spans":len(spans),
            "health":dict(health),"recovery_ms":None}
    problems=[]
    def test(value,msg):
        if not value:
            problems.append(msg)
    test(health["timing_target_armed"]==1,"no unique upstream warmup")
    completion=[t for body,a,t in logs if body=="V5 completed "+directory.name and a.get("ros2.logger")=="timing.wheel_timer"]
    observed_log=bool(completion)
    test(bool(graph)==(mode in ("graph","selected")),"graph activation disagrees with mode")
    test(observed_log==(mode in ("graph","selected")),"real wheel rosout disagrees with mode")
    test(bool(topic)==(mode=="selected"),"selected traffic disagrees with mode")
    test(bool(spans)==(mode=="callback"),"timer activation disagrees with mode")
    test(bool(histograms) == (mode == "callback"), "timer histogram activation disagrees with mode")
    if mode == "callback":
        durations = timer_durations(spans, witness, callable_ns)
        if callable_ns is not None:
            durations["boundary"] = "CPython PY_START/PY_RETURN"
            durations["body_comparison"] = timer_durations(spans, witness)
        result["timer_durations"] = durations
        test(not durations["outliers"], "exported timer duration differs from independent witness")
        if histograms:
            _, count, total, bounds, buckets = max(histograms, key=lambda h: h[0])
            result["timer_histogram_count"] = count
            if edges is not None:
                result["timer_deadlines"] = timer_deadlines(spans, metrics, witness, edges,
                                                            limits["deadline_us"] * 1000, histograms)
                test(result["timer_deadlines"]["witnessed_misses"] <= limits["max_deadline_misses"],
                     "callable return exceeded the deadline budget")
            test(len(spans) <= count <= durations["witnessed"], "timer histogram coverage differs from the witness")
            if regime == "healthy":
                test(count == durations["witnessed"], "timer histogram omitted a healthy invocation")
                expected_buckets = [0] * len(buckets)
                for span in spans:
                    seconds = (span.end_ns - span.start_ns) / 1e9
                    expected_buckets[bisect_left(bounds, seconds)] += 1
                result["timer_histogram_buckets_match_spans"] = tuple(expected_buckets) == buckets
                test(result["timer_histogram_buckets_match_spans"],
                     "healthy timer histogram buckets differ from trace durations")
                seconds = sum(s.end_ns - s.start_ns for s in spans) / 1e9
                test(math.isclose(total, seconds, rel_tol=1e-12, abs_tol=1e-9),
                     "healthy timer histogram sum differs from trace durations")
    if regime=="healthy":
        test(not any(p["injected"] for p in packets),"unexpected outage in healthy trial")
        if mode=="selected":
            test(result["observed_topic_count"]==len(witness["rows"]),"selected receipts do not match emitted messages")
        if mode=="callback":
            test(len(spans)==len(witness["rows"])+len(witness["outside_window_rows"]),"timer span count differs from real invocations")
    else:
        start=phases["fault_begin"]["steady_ns"]; cut=phases["restored"]["steady_ns"]; unix=phases["restored"]["unix_ns"]
        test(begin<start<cut<end and any(start<=r[1]<=cut for r in witness["rows"]),"fault did not overlap actual wheel work")
        if regime=="outage":
            rejected=[p for p in packets if p["injected"]]
            test(bool(rejected) and all(start<=p["began_ns"]<=cut and p["status"]==503 for p in rejected),"no measured outage responses inside phase")
            test(health["export_failed"]>0,"no terminal export loss on recovered OTLP")
        else:
            from saturation import FRAMES_PER_STREAM,STREAMS,MAX_ROUNDS, FENCE, ADMISSION
            raw=parse(directory/"pressure.json")
            rounds=min(MAX_ROUNDS,max(1,(limits["periods"]+12)//25))
            test(raw["sessions"]==STREAMS and raw["rounds"]==len(raw["bursts"])==rounds and
                 raw["offered"]==rounds*STREAMS*FRAMES_PER_STREAM,"incomplete fixed pressure")
            test(all(start<=a<=b<=cut for a,b in raw["bursts"]),"pressure bursts outside declared fault")
            test(health[FENCE]==1 and 0<raw["offered"]-health[ADMISSION]<=health["input_full"] and health[ADMISSION]>0,
                 "offered/admitted/lost pressure did not reconcile")
        owned=[time for name,a,v,stamp,time in metrics if name=="ros2.collection.events" and
               a.get("reason")=="timing_target_recovered" and v==1 and stamp>=unix and time>=cut]
        fresh=owned
        if mode=="callback":
            fresh=[s.receipt_ns for s in spans if s.start_ns>=unix and s.receipt_ns>=cut]
        elif mode=="graph":
            # Gauge timestamps belong to metric export. The end-of-grid ROS warning supplies
            # independent proof that this observer took and exported a new ROS event after recovery.
            gauges=[t for stamp,t in graph if stamp>=unix and t>=cut]
            fresh=[max(min(gauges),min(completion))] if gauges and completion and min(completion)>=end else []
        elif mode=="selected":
            # Each callback publishes exactly once after its start. A receipt above this maximum
            # possible pre-restore count necessarily includes an actual post-restore publication.
            prior=sum(started<=cut for _,started,_ in witness["rows"])
            fresh=[t for v,stamp,t in topic if stamp>=unix and t>=cut and v>prior]
        test(bool(owned and fresh),"missing fresh post-restoration transport or mode-specific signal")
        if owned and fresh:
            result["recovery_ms"]=(max(min(owned),min(fresh))-cut)/1e6
    return result,problems


def witness_identity(witness, plan, manifest):
    keys=("period_ns","rclpy","python","rmw","ros_distro","cpu")
    require(witness["rmw"]==plan["rmw"] and witness["ros_distro"]=="lyrical" and
            witness["cpu"]==manifest["host"]["machine"] and witness["period_ns"]==10_000_000,"wheel identity differs")
    require(all(type(witness[k]) is int and witness[k]>=0 for k in ("first_release_ns","anchor_error_ns")) and
            numeric(witness["cpu_percent_one_core"]) and type(witness["peak_rss_bytes"]) is int and witness["peak_rss_bytes"]>0,
            "invalid clock or CPU/RSS witness")
    require(all(len(r)==3 and all(type(v) is int and v>=0 for v in r)
                for r in witness["rows"]+witness["outside_window_rows"]),"invalid wheel release row")
    return {key:witness[key] for key in keys}


def failed_case(result):
    return (result["measurement"] != "measured" or bool(result["workload_issues"])
            or bool(result["functional_issues"]) or bool(result["budget_issues"]))


def validate_deployment(plan, machine):
    if plan["classification"] == "representative-target":
        require(plan.get("budgets") is not None, "representative campaign requires frozen budgets")
        if machine.lower() in ("arm64", "aarch64"):
            require(plan.get("physical_arm64_host") is True,
                    "ARM64 release qualification deferred until a physical host is designated")


def verify_product(executables, manifest):
    # Retained schema 1–3 campaigns pin the original member name in their manifests.
    member = "roskva-agent" if manifest["schema"] == 4 else "ros2-otel-agent"
    require(executables["agent"] == manifest["product_member_hashes"][member] and
            executables["gateway"] == manifest["gateway_sha256"], "sampled product fingerprint differs")


def score_campaign(out, *, through="enabled"):
    manifest=parse(out/"manifest.json"); plan=parse(out/"plan.json"); limits=parse(out/"wheel-limits.json")
    validate(plan,limits)
    require(digest(out/"plan.json")==manifest["plan_sha256"] and digest(out/"wheel-limits.json")==manifest["limits_sha256"]==
            digest(Path(__file__).with_name("example-limits.json")),"predeclared limits or plan changed")
    expected=[f"r{i:02d}-{r}-{m}" for i in range(1,plan["repetitions"]+1) for r in REGIMES for m in MODES]
    require(manifest["cases"]==expected,"predeclared matrix is incomplete")
    schema=manifest["schema"]
    require(schema in (1,2,3,4),"unknown campaign schema")
    if schema >= 3:
        validate_deployment(plan, manifest["host"]["machine"])
        require(through in ("ordinary", "off", "enabled"), "unknown campaign stage")
        for filename in FIXTURES if schema == 4 else ("callable_probe.py", "callable_audit.py"):
            require(manifest["fixture_hashes"][filename] == digest(Path(__file__).with_name(filename)),
                    "callable witness source differs from manifest")
    clean={}
    if schema>=2:
        after=parse(out/"gateway-after.json")
        require(manifest["listener"] and after["listener"]==manifest["listener"] and manifest["boot_id"]==manifest["listener"]["process_identity"]["boot_id"]
                and after["exe_sha256"]==manifest["gateway_sha256"] and after["config_sha256"]==manifest["gateway_config_sha256"],
                "gateway listening process/configuration changed")
        if manifest["gateway_kind"]=="operator gateway":
            require(after["config_sha256"]==plan["deployment_config_sha256"],"external gateway configuration differs")
        controls=[f"r{i:02d}-ordinary" for i in range(1,plan["repetitions"]+1)]
        require(controls==manifest["clean_controls"],"ordinary controls missing from plan")
        for name in controls:
            path=out/name
            try:
                require(not (path/"error.json").exists(),"ordinary wheel execution failed")
                w=parse(path/"witness.json")
                identity=witness_identity(w,plan,manifest)
                reading,issues=score(w,limits)
                control = parse(path/"control.json")
                if schema >= 3:
                    invocation_durations(w, parse(path/"edges.json"), control["pid"])
                    if budgets := plan.get("budgets"):
                        for key in ("p99_callback_us", "p99_release_to_finish_us"):
                            if reading[key] is None or reading[key] > budgets[key]:
                                issues.append(f"ordinary {key} exceeds limit or is unavailable")
                        for key in ("cpu_percent_one_core", "peak_rss_bytes"):
                            if reading[key] > budgets[key]["wheel"]:
                                issues.append(f"ordinary {key} exceeds wheel budget")
                clean[name]={"identity":identity,"timing":reading,"issues":issues,"exe_sha256":control["exe_sha256"]}
            except (OSError,ValueError,KeyError,TypeError,IndexError,ArithmeticError) as exc:
                clean[name]={"issues":[str(exc)]}
    results={}
    baseline = "pass"
    if schema >= 3:
        if any(control["issues"] for control in clean.values()):
            baseline = "ordinary_failed"
        elif through == "ordinary":
            baseline = "ordinary_passed"
        # Evaluate every control before allowing any enabled case, even on replay.
        expected.sort(key=lambda name: not name.endswith("-off"))
    for name in expected:
        if schema >= 3:
            if baseline == "ordinary_failed" or through == "ordinary":
                break
            if not name.endswith("-off") and (baseline == "off_failed" or through == "off"):
                break
        path=out/name
        rep,regime,mode=name.split("-")
        result={"measurement":"incomplete","functional_issues":[],"workload_issues":[],"budget_issues":[]}
        results[name]=result
        try:
            case=parse(path/"case.json"); w=parse(path/"witness.json")
            require(not (path/"error.json").exists(),"case setup or acquisition failed")
            require((case["mode"],case["regime"],case["scope"])==(mode,regime,name),"case identity differs")
            identity=witness_identity(w,plan,manifest)
            timing,work=score(w,limits)
            rows=read_lines(path/"samples.ndjson")
            if schema>=2:
                require(rows and all(row["roles"]["gateway"]["identity"]==manifest["listener"]["process_identity"] and
                        all(p["identity"]["boot_id"]==manifest["boot_id"] for p in row["roles"].values())
                        for row in rows),"sampler boot or gateway listener identity differs")
            res=resources(rows,w,plan,limits,case,parse(path/"exe-after.json"))
            verify_product(case["exe_before"], manifest)
            callable_ns = edges = None
            if schema >= 3:
                probe = parse(path/"edges.json")
                callable_ns = invocation_durations(w, probe, case["pids"]["wheel"])
                if schema == 4:
                    edges = probe["events"]
            sig,issues=condition(path,w,case,limits,callable_ns,edges)
            result.update(measurement="measured",timing=timing,resources=res,signals=sig,functional_issues=issues,workload_issues=work)
            if schema>=2:
                ordinary=clean[f"{rep}-ordinary"]
                require(ordinary.get("identity")==identity and ordinary["exe_sha256"]==case["exe_before"]["wheel"],"ordinary runtime/architecture or executable differs")
                if ordinary["issues"]:
                    work.append("ordinary no-agent baseline failed")
                if (timing["p99_start_jitter_us"] is not None and ordinary["timing"]["p99_start_jitter_us"] is not None and
                    timing["p99_start_jitter_us"]-ordinary["timing"]["p99_start_jitter_us"]>limits["max_p99_jitter_increase_us"]):
                    work.append("p99 start jitter increase over ordinary baseline exceeded")
            if mode=="off":
                increase=0
            else:
                base=results[f"{rep}-{regime}-off"]
                require(base["measurement"]=="measured","incomplete paired off baseline")
                if base["workload_issues"] or base["functional_issues"]:
                    work.append("paired off baseline failed")
                if timing["p99_start_jitter_us"]-base["timing"]["p99_start_jitter_us"]>limits["max_p99_jitter_increase_us"]:
                    work.append("p99 start jitter increase exceeded")
                increase=max(0,res["roles"]["wheel"]["peak_rss_bytes"]-base["resources"]["roles"]["wheel"]["peak_rss_bytes"])
            result["capture_peak_rss_increase_bytes"]=increase
            if b:=plan.get("budgets"):
                targets={k:(timing[k],b[k]) for k in ("p99_callback_us","p99_release_to_finish_us")}
                targets.update({k:(sig[k],b[k]) for k in ("upstream_body_bytes","all_attempt_body_bytes")})
                targets["capture_peak_rss_increase_bytes"]=(increase,b["capture_peak_rss_increase_bytes"])
                if regime!="healthy":
                    targets["recovery_ms"]=(sig["recovery_ms"],b["recovery_ms"])
                for role,reading in res["roles"].items():
                    for k in ("cpu_percent_one_core","peak_rss_bytes"):
                        targets[role+"."+k]=(reading[k],b[k][role])
                for iface,reading in res["interfaces"].items():
                    for k,val in reading.items():
                        targets[iface+"."+k]=(val,b["interfaces"][iface][k])
                result["budget_issues"]=[k for k,(val,limit) in targets.items() if val is None or val>limit]
        except (DecodeError,OSError,ValueError,KeyError,TypeError,IndexError,ArithmeticError) as exc:
            result["measurement"]="incomplete"
            result["functional_issues"].append(str(exc))
        if schema >= 3 and mode == "off" and failed_case(result):
            baseline = "off_failed"
    complete = len(results) == len(expected) and all(r["measurement"] == "measured" for r in results.values())
    problems = baseline in ("ordinary_failed", "off_failed") or any(failed_case(r) for r in results.values())
    eligible=(schema>=2 and plan["classification"]=="representative-target" and plan.get("budgets") is not None and manifest["gateway_kind"]=="operator gateway")
    verdict="fail" if problems else ("pass" if eligible and complete else "unqualified")
    report = {"qualification_verdict":verdict,"measurement_complete":complete,"budget_status":"scored" if plan.get("budgets") else "unscored",
            "eligible_target":eligible,"ordinary_controls":clean,"cases":results}
    if schema >= 3:
        report["baseline_status"] = baseline
        report["unrun_cases"] = [name for name in expected if name not in results]
    return report

if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("directory",type=Path);ap.add_argument("--out",type=Path,required=True)
    a=ap.parse_args(); report=score_campaign(a.directory);save(a.out,report);print(report["qualification_verdict"])
    raise SystemExit(0 if report["qualification_verdict"]=="pass" else 1)
