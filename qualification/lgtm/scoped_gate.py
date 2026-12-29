# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Verify ROS observer signals and original callback OTLP requests through provisioned Grafana."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

GATEWAY = "http://127.0.0.1:4318"
GRAFANA = "http://127.0.0.1:3000"
PROXY = GRAFANA + "/api/datasources/proxy/uid/"
ROUTES = {"/v1/metrics", "/v1/traces", "/v1/logs"}


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def packet_rows(path):
    for line in path.read_text().splitlines():
        row = json.loads(line)
        body = base64.b64decode(row["protobuf_base64"], validate=True)
        if row["path"] not in ROUTES or not body:
            raise ValueError("invalid OTLP route or empty request")
        yield row["path"], body


def post(route, body):
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse

    if route not in ROUTES:
        raise ValueError("unknown OTLP path")
    request = Request(GATEWAY + route, data=body, headers={"Content-Type": "application/x-protobuf"})
    with urlopen(request, timeout=5) as response:
        data = response.read()
        messages = {"/v1/logs": ExportLogsServiceResponse, "/v1/traces": ExportTraceServiceResponse,
                    "/v1/metrics": ExportMetricsServiceResponse}
        partial = messages[route].FromString(data).partial_success
        if response.status != 200 or partial.ListFields():
            raise RuntimeError(f"{route}: HTTP {response.status} with OTLP response {data.hex()}")
        return response.status


def live(args):
    sys.path.insert(0, str(args.harness_root / 'verification/security'))
    sys.path.insert(0, str(args.product_root / 'verification'))
    import recovery_smoke
    import scopes

    class Tee(recovery_smoke.Receiver):
        def do_POST(self):
            payload = self.rfile.read(int(self.headers['Content-Length']))
            try:
                post(self.path, payload)
            except Exception as error:
                print("Live upstream failure", self.path, repr(error), file=sys.stderr, flush=True)
                self.send_error(503)
                return
            with self.server.changed:
                self.server.signals.append((self.path, payload))
                self.server.changed.notify_all()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

    with patch.object(recovery_smoke, 'Receiver', Tee):
        scopes.exercise(args.product_root / 'roskva-agent', args.out, args.first_domain, args.product_root)


def labels(attrs):
    return {a.key: getattr(a.value, a.value.WhichOneof('value')) for a in attrs}


def wire(path):
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    metrics, spans = [], []
    for route, body in packet_rows(path):
        if route == "/v1/metrics":
            for res in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                identity = labels(res.resource.attributes)
                for scope in res.scope_metrics:
                    for metric in scope.metrics:
                        kind = metric.WhichOneof('data')
                        for point in getattr(metric, kind).data_points:
                            value = point.count if kind == 'histogram' else point.as_int
                            metrics.append((metric.name, identity, labels(point.attributes), point.time_unix_nano, value))
        elif route == "/v1/traces":
            for res in ExportTraceServiceRequest.FromString(body).resource_spans:
                for scope in res.scope_spans:
                    for span in scope.spans:
                        spans.append(dict(resource=labels(res.resource.attributes), attributes=labels(span.attributes),
                            trace_id=span.trace_id.hex(), span_id=span.span_id.hex(), name=span.name, kind=span.kind,
                            status=span.status.code, start=span.start_time_unix_nano, end=span.end_time_unix_nano))
    return metrics, spans


class Queries:
    def __init__(self, folder):
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=False)

    def require(self, name, endpoint, params, validate):
        url = PROXY + endpoint + '?' + urlencode(params)
        evidence = dict(endpoint=endpoint, parameters=params, attempts=0, status='pending')
        deadline = time.monotonic() + 70
        while True:
            evidence['attempts'] += 1
            try:
                with urlopen(Request(url, headers={'Accept': 'application/json'}), timeout=8) as reply:
                    evidence['response'] = json.load(reply)
                validate(evidence['response'])
                evidence.update(status='pass')
                save(self.folder / (name + '.json'), evidence)
                return
            except (AssertionError, OSError, ValueError, KeyError) as err:
                detail = err.read().decode(errors='replace') if isinstance(err, HTTPError) else str(err)
                evidence.update(status='pending', last_error=repr(err), error_detail=detail)
                if time.monotonic() >= deadline:
                    evidence['status'] = 'fail'
                save(self.folder / (name + '.json'), evidence)
                if evidence['status'] == 'fail':
                    raise RuntimeError(f"{name}: {detail}") from err
                time.sleep(2)

    def point(self, key, metric, dimensions, ts, expected):
        selector = metric + '{' + ','.join(k + '=' + json.dumps(v) for k,v in dimensions.items()) + '}'
        def check(result):
            rows = result['data']['result']
            assert len(rows) == int(expected is not None), (len(rows), expected)
            if expected is not None:
                assert float(rows[0]['value'][1]) == expected, (rows[0]['value'], expected)
        self.require(key, 'mimir/api/v1/query', {'query':selector,'time':f'{ts//10**9}.{(ts//10**6)%1000:03}'}, check)

    def traces(self, key, selector, by_id, replayed=False):
        assert by_id
        def check(result):
            rows = {trace['traceID'].zfill(32): trace for trace in result.get('traces', [])}
            assert set(rows) == set(by_id), (sorted(rows), sorted(by_id))
            for tid,row in rows.items():
                assert row['rootTraceName'] == by_id[tid]['name']
                source = by_id[tid]
                assert int(row['startTimeUnixNano']) == source['start']
                span, = row['spanSet']['spans']
                assert span['spanID'].zfill(16) == source['span_id']
                assert int(span['startTimeUnixNano']) == source['start']
                assert int(span['durationNanos']) == source['end'] - source['start']
        params = dict(q=selector, limit=100)
        # Historical replay enters a fresh Tempo ingester after the recorded source
        # interval. Search its recent spans by unique resource and test original
        # IDs and nanosecond timestamps on each returned span.
        if not replayed:
            params.update(start=min(row['start'] for row in by_id.values())//10**9 - 2,
                          end=max(row['end'] for row in by_id.values())//10**9 + 2)
        self.require(key, 'tempo/api/search', params, check)


def scope_checks(args, checks):
    folder = args.live_dir
    metrics, spans = wire(folder/'otlp.ndjson')
    for tag in ('alpha','beta'):
        witness = json.loads((folder/(tag+'-witness.json')).read_bytes())
        warm = json.loads((folder/(tag+'-warmup.json')).read_bytes())
        expected = dict()
        for sample in warm['events'] + witness['events']:
            pair = expected.setdefault((sample['gid'], sample['sequence']), {})
            pair[sample['phase']] = sample['stamp_ns']
        scope = 'domain-'+tag
        identity = {'ros2_scope':scope, 'robot_id':tag, 'instance':'agent-'+tag}
        rows = [row for row in spans if row['resource']['ros2.scope'] == scope and
                row['resource']['robot.id'] == tag and row['resource']['service.instance.id'] == 'agent-'+tag and
                row['name'] == '/robot/add' and row['kind'] == 3]
        assert sorted((r['start'],r['end']) for r in rows) == sorted((v['request'],v['response']) for v in expected.values())
        for name, prom, dims, n in (
            ('ros2.topic.observed.messages','ros2_topic_observed_messages',{'ros2_topic':'/robot/ticks'},len(witness['ticks'])),
            ('ros2.service.round_trip.duration','ros2_service_round_trip_duration_count',{'ros2_service':'/robot/add'},len(witness['replies']))):
            points = [(ts,v) for key,resource,attrs,ts,v in metrics if key == name and resource['ros2.scope'] == scope]
            for phase, value in [('warmup',1),('final',n+1)]:
                ts = max(t for t,v in points if v == value)
                checks.point(f'{tag}-{prom}-{phase}',prom,identity|dims,ts,value)
            other = 'beta' if tag == 'alpha' else 'alpha'
            cross_identity = {'ros2_scope':scope,'robot_id':other}
            checks.point(f'{tag}-{prom}-other-robot',prom,cross_identity|dims,ts,None)
        marker = witness['log_marker']
        def check_logs(result):
            markers = [entry[1] for stream in result['data']['result'] for entry in stream['values']]
            assert markers == [marker], markers
        start, end = min(row['start'] for row in rows), max(row['end'] for row in rows)
        checks.require(tag+'-warning','loki/loki/api/v1/query_range',dict(
            query='{service_name="roskva-agent",ros2_scope="'+scope+'",robot_id="'+tag+'"} |= "wheel scope marker"',
            start=start-10**9,end=end+10**9),check_logs)
        checks.traces(tag+'-services','{resource.ros2.scope = "'+scope+'" && resource.robot.id = "'+tag+
            '" && kind = client && span.ros2.service = "/robot/add"}',{r['trace_id']:r for r in rows})


def callback_checks(args, checks):
    for lang, source, boundary, other in [('rclcpp',args.cpp,'ros2.executor.dispatch','ros2.callback.invoke'),
                                           ('rclpy',args.python,'ros2.callback.invoke','ros2.executor.dispatch')]:
        if source is None:
            continue
        metrics, spans = wire(source)
        timers = [s for s in spans if s['name'] == boundary and s['attributes']['ros2.runtime'] == lang and
                  s['attributes']['ros2.kind'] == 'timer']
        assert timers and len({s['resource']['ros2.scope'] for s in timers}) == 1
        assert all(s['attributes']['ros2.boundary'] == boundary for s in timers)
        identity = timers[0]['resource']
        scope, instance = identity['ros2.scope'],identity['service.instance.id']
        points = [(ts,v) for key,res,dim,ts,v in metrics if key=='ros2.callback.duration' and
                  res==identity and dim=={'ros2.kind':'timer','ros2.runtime':lang,'ros2.boundary':boundary}]
        ts,count = max(points)
        assert count == len(timers), (count,len(timers))
        if lang == 'rclcpp':
            assert len(timers) == 6
        else:
            assert any(s['status']==2 and s['attributes']['ros2.outcome']=='error' for s in timers)
        dims = {'ros2_scope':scope,'instance':instance,'ros2_kind':'timer','ros2_runtime':lang,'ros2_boundary':boundary}
        checks.point(lang+'-timer-count','ros2_callback_duration_count',dims,ts,count)
        checks.point(lang+'-other-boundary','ros2_callback_duration_count',dims|{'ros2_boundary':other},ts,None)
        q = '{resource.ros2.scope = "'+scope+'" && resource.service.instance.id = "'+instance+'" && name = "'+boundary
        q += '" && span.ros2.kind = "timer" && span.ros2.runtime = "'+lang+'"}'
        checks.traces(lang+'-timer-spans', q, {s['trace_id']:s for s in timers}, replayed=True)
        if lang == 'rclpy':
            checks.traces('rclpy-exception',q[:-1]+' && status = error}',{s['trace_id']:s for s in timers if s['status']==2}, replayed=True)


def replay(args):
    receipt = {'mode':'original OTLP HTTP protobuf replay; IDs and timestamps preserved','sources':{}}
    for lang,path in [('cpp',args.cpp),('python',args.python)]:
        rows = []
        receipt['sources'][lang] = dict(file=str(path),sha256=digest(path),responses=rows)
        for route,body in packet_rows(path):
            rows.append(dict(path=route,bytes=len(body),sha256=hashlib.sha256(body).hexdigest(),status=post(route,body)))
            save(args.receipt,receipt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest='cmd',required=True)
    live_cmd = cmds.add_parser('live')
    live_cmd.add_argument('--product-root',type=Path,required=True)
    live_cmd.add_argument('--harness-root',type=Path,required=True)
    live_cmd.add_argument('--first-domain',type=int,default=161)
    live_cmd.add_argument('--out',type=Path,required=True)
    rep = cmds.add_parser('replay')
    rep.add_argument('--receipt',type=Path,required=True)
    check = cmds.add_parser('query')
    check.add_argument('--live-dir',type=Path,required=True)
    check.add_argument('--out',type=Path,required=True)
    for command in (rep,check):
        command.add_argument('--python',type=Path,required=True)
        command.add_argument('--cpp',type=Path,required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error('requires enabled assertions')
    if args.cmd=='live':
        live(args)
    elif args.cmd=='replay':
        if args.receipt.exists():
            parser.error('choose a fresh replay receipt')
        replay(args)
    else:
        queries=Queries(args.out)
        scope_checks(args,queries)
        callback_checks(args,queries)


if __name__ == '__main__':
    main()
