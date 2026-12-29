# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Decode and independently verify both raw OTLP streams from ros_userland.py."""
import argparse
import base64
from collections import Counter
import json
from pathlib import Path

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


def attributes(values):
    return {pair.key: pair.value.string_value for pair in values}


def unpack(folder, expected_scope=None):
    expected_scope = expected_scope or "amd64-" + folder.name
    spans, logs, metrics, packets = [], [], {}, Counter()
    formats = {'/v1/traces': (ExportTraceServiceRequest, 'resource_spans'),
               '/v1/metrics': (ExportMetricsServiceRequest, 'resource_metrics'),
               '/v1/logs': (ExportLogsServiceRequest, 'resource_logs')}
    for line in (folder/'otlp.ndjson').read_bytes().splitlines():
        packet = json.loads(line)
        route = packet['path']
        schema, field = formats[route]
        payload = schema.FromString(base64.b64decode(packet['protobuf_base64'], validate=True))
        packets[route] += 1
        for resource in getattr(payload, field):
            identity = attributes(resource.resource.attributes)
            assert identity['ros2.scope'] == expected_scope
            assert identity['service.name'] == 'roskva-agent'
            for scope in getattr(resource, field.replace('resource_', 'scope_')):
                assert scope.scope.name == 'roskva'
                if route == '/v1/traces':
                    for span in scope.spans:
                        assert 0 < span.start_time_unix_nano <= span.end_time_unix_nano
                        assert any(span.trace_id) and any(span.span_id)
                        spans.append({'name': span.name, 'kind': int(span.kind), 'attributes': attributes(span.attributes),
                                      'trace_id': span.trace_id.hex(), 'span_id': span.span_id.hex()})
                elif route == '/v1/logs':
                    logs.extend({'body': row.body.string_value, 'severity': int(row.severity_number)} for row in scope.log_records)
                else:
                    for metric in scope.metrics:
                        data_type = metric.WhichOneof('data')
                        for point in getattr(metric, data_type).data_points:
                            labels = tuple(sorted(attributes(point.attributes).items()))
                            metrics[metric.name, labels] = point.count if data_type == 'histogram' else point.as_int
    assert packets == json.loads((folder/'packet-counts.json').read_bytes())
    return spans, metrics, logs, dict(packets)


def check(trial):
    preflight = json.loads((trial/'preflight.json').read_bytes())
    prefix = preflight.get('scope_prefix', 'amd64')
    namespace = '/' + prefix.replace('-', '_') + '_stock_wheel'
    spans, metrics, logs, packets = unpack(trial/'observer', prefix+'-observer')
    graph = metrics['ros2.graph.nodes', ()]
    tick_name = namespace + '/ticks'
    service_name = namespace + '/add'
    ticks = metrics['ros2.topic.observed.messages', (('ros2.topic', tick_name),)]
    calls = metrics['ros2.service.round_trip.duration', (('ros2.service', service_name),)]
    assert graph >= 2 and ticks > 0 and len(spans) == calls > 0
    assert all(row['kind'] == 3 and row['attributes'].get('ros2.service') == service_name for row in spans)
    warnings = [row for row in logs if row == {'body': 'wheel smoke tick received', 'severity': 13}]
    assert warnings
    observer = {'packets': packets, 'nodes': graph, 'tick_receipts': ticks, 'matched_warnings': len(warnings),
                'service_observations': calls, 'client_spans': spans}
    callback = check_callbacks(trial/'callback', prefix+'-callback')
    if preflight.get('callback_mode') == 'automatic':
        control = json.loads((trial/'automatic-profile.json').read_bytes())
        member, = control['matching_members']
        assert control['runtime_matches'] and control['target_started'] and control['exit'] == 0
        command = json.loads((trial/'callback/command.json').read_bytes())
        assert '--strict' in command and '--profile' not in command
        marker, = [json.loads(line) for line in (trial/'callback/wheel.log').read_text().splitlines()
                   if line.startswith('{"event": "provider_ready"')]
        assert marker['profile'] == json.loads((trial/'runtime-profile.json').read_bytes())
        assert all(s['attributes']['ros2.process.instance'] == marker['process'] for s in callback['callable_spans'])
        callback['automatic_matching_member'] = member
    return {'verdict': 'pass', 'execution': preflight['execution'], 'observer': observer, 'callback': callback}


def check_callbacks(directory, scope='amd64-callback'):
    spans, metrics, _, packets = unpack(directory, scope)
    kinds = Counter(row['attributes']['ros2.kind'] for row in spans)
    assert kinds.keys() == {'timer', 'service', 'subscription'}
    assert len({row['attributes']['ros2.invocation'] for row in spans}) == len(spans)
    witness = json.loads((directory/'wheel-witness.json').read_bytes())
    assert witness['reply'] == 42 and witness['published_tick'] == 71 and 71 in witness['observed_feedback']
    for row in spans:
        attrs = row['attributes']
        assert row['name'] == attrs['ros2.boundary'] == 'ros2.callback.invoke'
        assert row['kind'] == 1 and attrs['ros2.runtime'] == 'rclpy' and attrs['ros2.outcome'] == 'ok'
        assert attrs['ros2.process.instance'].startswith(str(witness['wheel_pid']) + '-')
    for kind, count in kinds.items():
        labels = (('ros2.boundary', 'ros2.callback.invoke'), ('ros2.kind', kind), ('ros2.runtime', 'rclpy'))
        assert metrics['ros2.callback.duration', labels] == count
    return {'packets': packets, 'application': witness, 'callback_histograms_and_spans': dict(kinds), 'callable_spans': spans}


def check_rollback(trial, plan):
    matrix = json.loads((trial / 'matrix.json').read_bytes())
    scope = plan['scope_prefix'] + '-callback'
    out = {}
    for name in ('ordinary-before', 'automatic-strict', 'ordinary-after'):
        directory = trial / name
        row = matrix[name]
        assert row['functional'] == 'pass' and row['shutdown']['exit_code'] == 0
        assert row['shutdown']['signal'] == 'SIGINT' and not row['shutdown']['forced']
        witness = json.loads((directory / 'wheel-witness.json').read_bytes())
        command = json.loads((directory / 'command.json').read_bytes())
        assert witness['reply'] == 42 and witness['published_tick'] == 71 and 71 in witness['observed_feedback']
        assert '--profile' not in command and ('--strict' in command) == (name == 'automatic-strict')
        if name == 'automatic-strict':
            result = check_callbacks(directory, scope)
            marker, = row['provider_ready_events']
            assert marker['profile'] == plan['runtime_profile']
            assert all(s['attributes']['ros2.process.instance'] == marker['process'] for s in result['callable_spans'])
            assert all(result['callback_histograms_and_spans'][kind] == 1 for kind in ('subscription', 'service'))
        else:
            spans, metrics, logs, packets = unpack(directory, scope)
            assert not (spans or logs or row['provider_ready_events'])
            assert not any(key.startswith('ros2.callback.') for key, _ in metrics)
            assert not any('roskva.py' in arg for arg in command)
            marks = []
            for line in (directory / 'otlp.ndjson').read_bytes().splitlines():
                packet = json.loads(line)
                assert packet['path'] == '/v1/metrics'
                data = ExportMetricsServiceRequest.FromString(base64.b64decode(packet['protobuf_base64'], validate=True))
                for resource in data.resource_metrics:
                    for group in resource.scope_metrics:
                        for metric in group.metrics:
                            if metric.name == 'ros2.collection.events':
                                marks.extend(p.as_int for p in metric.sum.data_points
                                             if attributes(p.attributes) == {'reason': 'stock_window_marker'})
            assert marks == sorted(marks) and set(marks) == {1, 2}
            result = {'application': witness, 'packets': packets, 'stock_window_markers': marks,
                      'callback_spans': 0, 'callback_histograms': 0}
        out[name] = {**result, 'shutdown': row['shutdown']}
    return {'verdict':'pass', 'execution':plan['execution'], 'arch':plan['arch'],
            'archive_sha256':plan['candidate_sha256'], 'matching_profile':plan['matching_member'],
            'cases':out}



if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('trial', type=Path)
    parser.add_argument('--out', type=Path, required=True, help='new receipt file')
    parser.add_argument('--automatic-profile', action='store_true', help='check the paired default-launch trial')
    args = parser.parse_args()
    if not __debug__:
        parser.error('enable assertions for qualification')
    plan_path = args.trial/'plan.json'
    plan = json.loads(plan_path.read_bytes()) if plan_path.is_file() else {}
    if args.automatic_profile and plan.get('bracket_stock'):
        audit = check_rollback(args.trial, plan)
    elif args.automatic_profile:
        matrix = json.loads((args.trial/'matrix.json').read_bytes())
        pairs = {}
        for signal_name in ('sigint', 'sigterm'):
            stock = args.trial/('stock-' + signal_name)
            traced = args.trial/('automatic-' + signal_name)
            command = json.loads((traced/'command.json').read_bytes())
            assert '--strict' in command and '--profile' not in command
            assert all(matrix[folder.name]['functional'] == 'pass' for folder in (stock, traced))
            result = check_callbacks(traced)
            reply = json.loads((stock/'wheel-witness.json').read_bytes())
            assert reply['reply'] == result['application']['reply'] == 42
            assert 71 in reply['observed_feedback']
            result['stock_shutdown'] = matrix[stock.name]['shutdown']
            result['automatic_shutdown'] = matrix[traced.name]['shutdown']
            pairs[signal_name] = result
        audit = {'verdict':'pass','execution':'emulated','qualification':'automatic profile functional', 'pairs':pairs}
    else:
        audit = check(args.trial)
    with args.out.open('x') as output:
        json.dump(audit, output, indent=2)
        output.write('\n')
    print('Both streams passed scoped wire and application checks')
