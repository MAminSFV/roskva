# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run a four-case stock vs packaged nested executor dispatch trial on ROS 2 Lyrical."""
from argparse import ArgumentParser
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from zipfile import ZipFile

import rclpy
from ament_index_python.packages import get_package_prefix
from composition_interfaces.srv import LoadNode
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from rclpy.utilities import get_rmw_implementation_identifier
from std_srvs.srv import Trigger

from evidence import collector, free_port, start
from nested_timing import compare
from qualify import call, digest
from qualify_handlers import HandlerEvidence, health_marker, wait_until
from workload_process import mapped_files, workload_pid
from launch_profile import host_profile


STEP = '/wheel/nested_step'
WITNESS = '/wheel/nested_witness'
LOAD = '/wheel_container/_container/load_node'
CASES = ('stock-single-threaded', 'stock-multi-threaded', 'traced-single-threaded', 'traced-multi-threaded')
EXPECTED_SERVICES = {LOAD: 1, WITNESS: 2, STEP: 3}
EXPECTED_HISTOGRAM = {'service': 6, 'timer': 3}
LIMITS = Path(__file__).with_name('dispatch-timing-limits.json')


class NestedEvidence(HandlerEvidence):
    def ingest(self, body):
        self.record_body('/v1/traces', body)
        request = ExportTraceServiceRequest.FromString(body)
        rows = []
        for resource in request.resource_spans:
            resource_attributes = {a.key: a.value.string_value for a in resource.resource.attributes}
            for scope in resource.scope_spans:
                for span in scope.spans:
                    rows.append({
                        **{a.key: a.value.string_value for a in span.attributes},
                        'name': span.name, 'start': span.start_time_unix_nano, 'end': span.end_time_unix_nano,
                        'trace_id': span.trace_id.hex(), 'span_id': span.span_id.hex(),
                        'parent_span_id': span.parent_span_id.hex(), 'span_kind': int(span.kind),
                        'status': int(span.status.code), 'resource': resource_attributes,
                        'instrumentation_scope': scope.scope.name,
                    })
        with self.lock:
            self.spans.extend(rows)


def write(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')


def packaged_inputs(bundle, core_zip, companion_zip, agent):
    with ZipFile(core_zip) as archive:
        expected = hashlib.sha256(archive.read('roskva-agent')).hexdigest()
        if expected != digest(agent):
            raise ValueError('Rust executable differs from its core ZIP')
    with ZipFile(companion_zip) as archive:
        members = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()}
    for name, expected in members.items():
        if digest(bundle/name) != expected:
            raise ValueError(f'extracted companion differs from its ZIP at {name}')
    return members


def census(state, pid, scope):
    spans = state['spans']
    counts = Counter(row['ros2.entity'] for row in spans if row.get('ros2.kind') == 'service')
    kinds = Counter(row.get('ros2.kind') for row in spans)
    processes = {row.get('ros2.process.instance', '') for row in spans}
    invocations = {row.get('ros2.invocation', '') for row in spans}
    identifiers = {row['span_id'] for row in spans}
    return {
        'service_spans_by_entity': dict(counts), 'spans_by_kind': dict(kinds),
        'histogram_counts': state['histogram_counts_by_kind'],
        'native_capture_loss': state['agent_health'].get('native_capture_loss', 0),
        'pid_and_incarnation_match': len(processes) == 1 and next(iter(processes)).startswith(f'{pid}-'),
        'all_invocations_unique': len(invocations) == len(spans) and '' not in invocations,
        'all_span_ids_unique': len(identifiers) == len(spans) and all(len(s) == 16 and int(s, 16) for s in identifiers),
        'resource_identity_matches': all(row['resource'].get('ros2.scope') == scope and
                                         row['resource'].get('service.name') == 'roskva-agent' and
                                         row['instrumentation_scope'] == 'roskva' for row in spans),
    }


def full_coverage(values):
    return (values['service_spans_by_entity'] == EXPECTED_SERVICES and
            values['spans_by_kind'] == values['histogram_counts'] == EXPECTED_HISTOGRAM and
            values['native_capture_loss'] == 0 and values['pid_and_incarnation_match'] and
            values['all_invocations_unique'] and values['all_span_ids_unique'] and values['resource_identity_matches'])


def run(args, paths, hashes):
    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    mode, executor = args.case.split('-', 1)
    ordinary = mode == 'stock'
    scope = 'nested-' + args.case
    limits = json.loads(LIMITS.read_bytes())
    manifest = {
        'started_utc': datetime.now(timezone.utc).isoformat(), 'case': args.case, 'domain': args.first_domain,
        'sample_rate': 1, 'host': host_profile(), 'rmw': get_rmw_implementation_identifier(),
        'limits': limits, 'command': [sys.executable, *sys.argv], 'hashes_before': hashes,
        'files': {k: str(p) for k, p in paths.items()}, 'expected_traced_histograms': EXPECTED_HISTOGRAM,
        'expected_traced_service_calls': EXPECTED_SERVICES, 'expected_replies': ['1:ok', '2:caught', '3:ok'],
    }
    write(out/'manifest.json', manifest)
    result = {'ordinary_launch': ordinary, 'executor': executor, 'domain': args.first_domain,
              'responses': [], 'witness': None, 'scope': scope, 'verdict': 'fail'}
    with (out/'otlp.ndjson').open('x') as wire:
        evidence = NestedEvidence(wire)
        try:
            with ExitStack() as stack:
                env = {k: v for k, v in os.environ.items() if not k.startswith(('OTEL_', 'ROSKVA_'))}
                env.update(ROS_DOMAIN_ID=str(args.first_domain), ROS_AUTOMATIC_DISCOVERY_RANGE='LOCALHOST',
                           ROSKVA_TOKEN=secrets.token_hex(24), ROSKVA_PORT=str(free_port()),
                           ROSKVA_SCOPE=scope, ROSKVA_SAMPLE_RATE='1', NO_PROXY='127.0.0.1',
                           OTEL_EXPORTER_OTLP_ENDPOINT=collector(stack, evidence))
                start(stack, [str(paths['agent']), 'serve'], env)
                health_marker(env, evidence, 'nested_trial_started')
                report = out/'loaded-runtime.txt'
                env['ROSKVA_NATIVE_REPORT'] = str(report)
                launch = [str(paths['container'])] if ordinary else [sys.executable, str(paths['launcher']), 'run', '--strict', '--']
                command = [*launch, '--executor-type', executor, '--ros-args', '-r', '__node:=wheel_container']
                result['workload_command'] = command
                workload = start(stack, command, env)
                pid = workload_pid(stack, workload, paths['container'], not ordinary)
                result['workload_pid'] = pid
                rclpy.init(args=[], domain_id=args.first_domain)
                stack.callback(rclpy.try_shutdown)
                node = rclpy.create_node('nested_witness_driver', enable_rosout=False, start_parameter_services=False)
                stack.callback(node.destroy_node)
                loader = node.create_client(LoadNode, LOAD)
                request = LoadNode.Request(package_name='roskva_nested_component', plugin_name='wheel::NestedProbe')
                loaded = call(node, loader, request)
                result['component'] = {'name': loaded.full_node_name, 'unique_id': loaded.unique_id}
                maps = mapped_files(pid)
                names = ('container', 'fixture', 'stock', 'provider')
                result['mapped_files'] = {name: str(paths[name]) for name in names if paths[name] in maps}
                expected_maps = {'container', 'fixture', 'stock' if ordinary else 'provider'}
                if set(result['mapped_files']) != expected_maps:
                    raise AssertionError(f'Unexpected live workload mapping: {result["mapped_files"]}')
                step = node.create_client(Trigger, STEP)
                witness = node.create_client(Trigger, WITNESS)
                before = json.loads(call(node, witness, Trigger.Request()).message)
                result['before'] = before
                assert before['pid'] == pid and before['steps'] == []
                if not ordinary:
                    wait_until(lambda: any(row.get('ros2.entity') == WITNESS for row in evidence.snapshot()),
                               'no exported pre-step witness service span')
                for expected in manifest['expected_replies']:
                    answer = call(node, step, Trigger.Request())
                    result['responses'].append(answer.message)
                    if answer.message != expected:
                        raise AssertionError(f'unexpected nested step answer: {answer.message}')
                result['witness'] = json.loads(call(node, witness, Trigger.Request()).message)
                assert result['witness']['pid'] == pid and workload.poll() is None
                if ordinary:
                    assert not report.exists(), 'stock workload emitted a private runtime marker'
                else:
                    report_pid, runtime = report.read_text().split('\n', 1)
                    assert int(report_pid) == pid and paths['provider'].samefile(runtime)
                    wait_until(lambda: full_coverage(census(evidence.state(), pid, scope)), 'incomplete nested dispatch census')
                health_marker(env, evidence, 'nested_trial_drained')
            state = evidence.state()
            result['census'] = census(state, pid, scope)
            if ordinary:
                assert not state['spans'] and not state['histogram_counts_by_kind']
            else:
                assert full_coverage(result['census'])
            result['timing'] = compare(result['witness'], state['spans'], limits, ordinary=ordinary)
            if result['timing']['verdict'] != 'pass':
                raise AssertionError('independent nested timing or outcome comparison failed')
            result['verdict'] = 'pass'
        except Exception as error:
            result['error'] = {'type': type(error).__name__, 'message': str(error)}
        finally:
            state = evidence.state()
            result.update(state)
            if 'workload_pid' in result:
                result['census'] = census(state, result['workload_pid'], scope)
            result['finished_utc'] = datetime.now(timezone.utc).isoformat()
            result['hashes_after'] = {k: digest(p) for k, p in paths.items()}
            if result['hashes_after'] != hashes:
                result.update(verdict='fail', integrity_error='qualification input changed')
            result['wire_sha256'] = digest(out/'otlp.ndjson')
            write(out/'result.json', result)
    return int(result['verdict'] != 'pass')


def main():
    parser = ArgumentParser(description=__doc__)
    for name in ('agent', 'bundle', 'core-archive', 'companion-archive', 'out'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--first-domain', type=int, default=97)
    parser.add_argument('--case', choices=CASES, help='one case; by default run all four once')
    args = parser.parse_args()
    if not __debug__ or os.getenv('ROS_DISTRO') != 'lyrical' or not 0 <= args.first_domain <= (229 if args.case else 226):
        parser.error('activate Lyrical and reserve a valid domain block with assertions enabled')
    args.out = args.out.resolve()
    args.bundle = args.bundle.resolve(strict=True)
    paths = {'agent': args.agent, 'launcher': args.bundle/'launch_profile.py', 'profile': args.bundle/'profile.json',
             'core_zip': args.core_archive, 'companion_zip': args.companion_archive,
             'provider': args.bundle/'lib/librclcpp.so', 'stock': Path(get_package_prefix('rclcpp'))/'lib/librclcpp.so',
             'container': Path(get_package_prefix('rclcpp_components'))/'lib/rclcpp_components/component_container',
             'fixture': Path(get_package_prefix('roskva_nested_component'))/'lib/libnested_component.so',
             'limits': LIMITS, 'scorer': Path(__file__).with_name('nested_timing.py'), 'driver': Path(__file__)}
    paths = {key: path.resolve(strict=True) for key, path in paths.items()}
    hashes = {key: digest(path) for key, path in paths.items()}
    members = packaged_inputs(args.bundle, args.core_archive, args.companion_archive, args.agent)
    if args.case:
        return run(args, paths, hashes)
    args.out.mkdir(parents=True, exist_ok=False)
    write(args.out/'plan.json', {'before_utc': datetime.now(timezone.utc).isoformat(), 'cases': CASES,
          'first_domain': args.first_domain, 'hashes': hashes, 'companion_member_sha256': members})
    verdicts = {}
    for index, name in enumerate(CASES):
        command = [sys.executable, str(paths['driver']), '--case', name, '--first-domain', str(args.first_domain+index),
                   '--agent', str(paths['agent']), '--bundle', str(args.bundle), '--core-archive', str(paths['core_zip']),
                   '--companion-archive', str(paths['companion_zip']), '--out', str(args.out/name)]
        with (args.out/(name+'.log')).open('xb') as log:
            trial = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT)
        verdicts[name] = trial.returncode
        print(name, trial.returncode, flush=True)
    write(args.out/'matrix.json', verdicts)
    return int(any(verdicts.values()))


if __name__ == '__main__':
    raise SystemExit(main())
