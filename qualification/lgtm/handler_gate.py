# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare a fingerprinted native handler trial and a real Python timer capture through Grafana."""
import argparse
import hashlib
import json
from pathlib import Path
import zipfile

from scoped_gate import Queries, callback_checks, digest, wire


def qualify(args):
    report = json.loads(args.handler_report.read_bytes())
    manifest = json.loads(args.handler_report.with_name(report['run_manifest']).read_bytes())
    assert report['verdict'] == report['outer_timing']['verdict'] == 'pass'
    assert report['mapped_files_verified'] == {'stock':False,'provider':True,'fixture':True,'container':True}
    assert manifest['hashes_before'] == report['hashes_after'] and report['unchanged_hashes_verified']
    assert digest(args.cpp) == report['wire_sha256']
    with zipfile.ZipFile(args.provider_archive) as zipped:
        provider = hashlib.sha256(zipped.read('lib/librclcpp.so')).hexdigest()
        profile = json.loads(zipped.read('profile.json'))['runtime']
        assert profile['provider'] == provider and profile['rmw'] == manifest['rmw']
    assert provider == report['hashes_after']['provider']
    with zipfile.ZipFile(args.core_archive) as zipped:
        agent = hashlib.sha256(zipped.read('roskva-agent')).hexdigest()
        assert json.loads(zipped.read('manifest.json'))['sha256']['roskva-agent'] == agent
    assert agent == report['hashes_after']['agent']
    metrics, spans = wire(args.cpp)
    resource = report['resource']
    assert all(s['resource'] == resource for s in spans)
    observed = {(s['trace_id'],s['span_id'],s['start'],s['end']) for s in spans}
    expected = {(s['trace_id'],s['span_id'],s['start_ns'],s['end_ns']) for s in report['trace_ids']}
    assert len(observed) == len(spans) and observed == expected
    checks = Queries(args.out)
    callback_checks(args, checks)
    boundary = 'ros2.executor.dispatch'
    all_services = [s for s in spans if s['name']==boundary and s['attributes']['ros2.kind']=='service']
    tested = [s for s in all_services if s['attributes']['ros2.entity']=='/wheel/probe_service']
    assert len(tested) == report['driver_call_counts']['/wheel/probe_service'] == 6
    assert all(s['attributes']['ros2.outcome']=='unknown' and s['attributes']['ros2.delivery']=='rmw' for s in tested)
    scope, instance = resource['ros2.scope'], resource['service.instance.id']
    dims = {'ros2.boundary':boundary,'ros2.runtime':'rclcpp','ros2.kind':'service'}
    last, count = max((t,c) for name,res,labels,t,c in metrics if
                      name=='ros2.callback.duration' and res==resource and labels==dims)
    assert count == len(all_services) == report['histogram_counts_by_kind']['service']
    selector = {'ros2_scope':scope,'instance':instance, **{k.replace('.','_'):v for k,v in dims.items()}}
    checks.point('rclcpp-service-count','ros2_callback_duration_count',selector,last,count)
    checks.point('rclcpp-service-other-boundary','ros2_callback_duration_count',
                 selector|{'ros2_boundary':'ros2.callback.invoke'}, last, None)
    traceql = ('{resource.ros2.scope = '+json.dumps(scope)+' && resource.service.instance.id = '+json.dumps(instance)+
               ' && span.ros2.kind = "service" && span.ros2.runtime = "rclcpp" && name = "ros2.executor.dispatch"'
               ' && span.ros2.entity = "/wheel/probe_service" && span.ros2.delivery = "rmw" && span.ros2.outcome = "unknown"}')
    checks.traces('rclcpp-probe-service-spans',traceql,{s['trace_id']:s for s in tested},replayed=True)
    files = {key: digest(value) for key,value in vars(args).items() if isinstance(value,Path) and value.is_file()}
    summary = dict(verdict='pass',mode='original OTLP callback captures replayed without modification',
                   sha256=files,provider_sha256=provider,agent_sha256=agent,independent_cpp_witness=report['witness'],
                   resource=resource,independent_service_calls=6,independent_timer_calls=6,
                   whole_process_service_histogram_count=count,raw_backend_queries=sorted(p.name for p in args.out.glob('*.json')))
    (args.out.parent/(args.out.name+'-receipt.json')).write_text(json.dumps(summary,indent=2)+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python', type=Path, help='also query a captured Python timer exception')
    for arg in ('cpp','handler-report','core-archive','provider-archive','out'):
        parser.add_argument('--'+arg,required=True,type=Path)
    if not __debug__:
        parser.error('requires enabled assertions')
    qualify(parser.parse_args())
