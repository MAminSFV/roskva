# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Independently compare stored Grafana responses with signed roles, ROS witnesses and sealed files."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET
from zipfile import ZipFile

ROOT=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'native/tests'))
from dispatch_timing import compare_interval, LIMITS
from handler_timing import parse_witness


def read(path):
    return json.loads(path.read_bytes())


def query(folder,name):
    record=read(folder/'queries'/(name+'.json'))
    assert record['status']=='pass' and record['attempts']>=1
    return record['response']


def histogram(folder,name,scope):
    rows=query(folder,name)['data']['result']
    assert rows and all(row['metric']['ros2_scope']==scope for row in rows)
    return [(row['metric'],int(row['value'][1])) for row in rows]


def spans(folder,name,expected_name,count,scope):
    rows=[]
    for trace in query(folder,name).get('traces',[]):
        span,=trace['spanSet']['spans']
        assert trace['rootServiceName']=='roskva-agent' and span['name']==trace['rootTraceName']==expected_name
        lo=int(span['startTimeUnixNano']); hi=lo+int(span['durationNanos'])
        tid=trace['traceID'].zfill(32); sid=span['spanID'].zfill(16)
        assert int(tid,16) and int(sid,16) and len(tid)==32 and len(sid)==16 and hi>=lo
        attrs={a['key']:a['value'].get('stringValue') for a in span['attributes']}
        assert attrs.get('ros2.scope')==scope
        rows.append({'trace_id':tid,'span_id':sid,'start':lo,'end':hi,'attributes':attrs})
    assert len(rows)==len({x['span_id'] for x in rows})==len({x['trace_id'] for x in rows})==count
    return sorted(rows,key=lambda r:r['start'])


def check_windows(traces,windows):
    assert len(traces)==len(windows)>0
    for row,w in zip(traces,windows,strict=True):
        assert w['begin_ns']<=row['start']<=row['end']<=w['end_ns']

def check_archives(case, release, languages):
    campaign = case.parent
    captured = {Path(name).name: digest for digest, name in
                (line.split(None, 1) for line in (campaign/'inputs.sha256').read_text().splitlines())}
    row = {'noble':'noble','debian':'debian13'}[case.name]
    names = {'core':'roskva-linux-aarch64.zip',
             case.name:f'roskva-rclcpp-32.0.3-robostack-cyclone-{row}-linux-aarch64.zip'}
    sums = {}
    for kind, filename in names.items():
        archive = release/filename
        sums[kind] = hashlib.sha256(archive.read_bytes()).hexdigest()
        assert captured[filename] == sums[kind]
        with ZipFile(archive) as zipped:
            members = {n:hashlib.sha256(zipped.read(n)).hexdigest() for n in zipped.namelist()}
        assert members == read(campaign/(kind+'-members.json'))
        if kind == 'core' and 'python' in languages:
            refs = read(case/'python/manifest.json')['references']
            assert refs['/archives/core.zip'] == sums[kind]
            assert all(members[path.removeprefix('/core/')] == h for path,h in refs.items() if path.startswith('/core/'))
        if 'cpp' in languages:
            inputs = read(case/'cpp/inputs.json')['sha256']
            if kind == 'core':
                assert inputs['/archives/core.zip'] == sums[kind] and inputs['/core/roskva-agent'] == members['roskva-agent']
            else:
                receipt = read(case/'cpp/receipt.json')
                assert receipt['files_unchanged'] and receipt['profile']['rmw']=='rmw_cyclonedds_cpp'
                assert inputs['/archives/companion.zip'] == sums[kind] and inputs['/bundle/lib/librclcpp.so'] == members['lib/librclcpp.so']
    stacks = [json.loads(line) for line in (campaign/'containers.ndjson').read_text().splitlines()]
    pins = {svc:p['image'] for svc,p in read(campaign/'pins.json')['services'].items()}
    assert {s['Service']:s['Image'] for s in stacks if s['State']=='running'} == pins
    assert len(stacks)==len(pins)==5 and not (campaign/'remaining-containers.txt').read_text().strip()
    return {'archives_sha256':sums,'live_images':pins}


def verify(case,languages=("python","cpp")):
    auth=read(case/'dds.json')
    assert auth['denied']=='RCLError' and auth['permitted'] and len(auth['plugins'])==3
    assert (case/'provision.log').read_text().splitlines().count('Verification successful')==6
    role_roots=[]
    for role in ('observer','driver','wheel'):
        policy=ET.parse(case/f'{role}.permissions.xml').find('permissions/grant')
        assert policy.findtext('default')=='DENY' and {i.text for i in policy.findall('*/domains/id')}=={str(auth['domain'])}
        role_roots.append(policy.findtext('subject_name'))
        if role=='observer':
            assert 'rt/access/private' in [i.text for i in policy.findall('deny_rule/subscribe/topics/topic')]
        governance=ET.parse(case/f'{role}.governance.xml').find('domain_access_rules/domain_rule')
        assert governance.findtext('allow_unauthenticated_participants')=='false' and governance.findtext('enable_join_access_control')=='true'
        assert governance.findtext('topic_access_rules/topic_rule/enable_read_access_control')=='true'
    assert len(set(role_roots))==3
    summary={'domain':auth['domain'],'signed_subjects':role_roots,'security_plugin_sha256':auth['plugins']}
    for language in languages:
        p=case/language
        assert (case/(language+'.exit')).read_text().strip()=='0'
        witness=read(p/'witness.json')
        for child in ('wheel','observer'):
            assert '/keys/enclaves/live/'+child in (p/(child+'.log')).read_text()
        if language=='python':
            manifest=read(p/'manifest.json'); scope=manifest['resource']['ros2_scope']; service=manifest['service']
            assert [r['result'] for r in witness['replies']]==[22,28,36] and [r['echoed'] for r in witness['ticks']]==[11,29]
            windows=witness['replies']; runtime='rclpy'; boundary='ros2.callback.invoke'
            status=read(p/'agent-status.json'); counts=status['callbacks'][0]['counts']
            assert counts['service']==3 and counts['subscription']==2 and counts['timer']>=1
            server=spans(p,'service-traces',boundary,3,scope); check_windows(server,windows)
            observed=histogram(p,'callback-histogram',scope); logname='wheel-warnings'; expected_logs=2
            assert histogram(p,'tick-count',scope)[0][1]==2 and histogram(p,'graph',scope)[0][1]>=2
        else:
            manifest=read(p/'inputs.json'); scope=manifest['scope'];service='/wheel/probe_service';runtime='rclcpp';boundary='ros2.executor.dispatch'
            assert witness['replies']==['1','2','3','4','5','6']; windows=witness['call_windows']; status=read(p/'status.json')
            if (p/'client-path-preflight.json').exists():
                preflight=read(p/'client-path-preflight.json')
                assert preflight['confirmed'] and preflight['completed_replies']==0
                assert 0 < len(preflight['request_times_ns']) <= 21
                assert max(preflight['request_times_ns']) < windows[0]['begin_ns']
                assert f'service {service}: service_client_events_seen' in (p/'observer.log').read_text()
                summary['request_only_preflight']=preflight
            counts={'timer':6,'service':sum(witness['driver_calls'].values())+1}
            assert status['callbacks'][0]['counts']['service']==counts['service']
            ledger=parse_witness(witness['raw']); clock=json.loads(LIMITS.read_bytes()); server=[]
            for k in ('timer','service'):
                found=spans(p,'tempo-live-'+k,boundary,6,scope); _,cal,rows=ledger[k]
                for (a,b) in zip(found,rows,strict=True):
                    attrs=a['attributes']
                    assert attrs['ros2.process.instance'].startswith(f"{witness['pid']}-")
                    assert attrs['ros2.kind']==k and attrs['ros2.runtime']=='rclcpp'
                    test=compare_interval(b,{**a,'ros2.invocation':attrs['ros2.invocation']},cal['steady_resolution_ns'],cal['system_resolution_ns'],clock['max_clock_uncertainty_ns'])
                    errors=test['absolute_error_bounds_ns']; assert set(errors)=={'start','end','duration'} and all(hi<=clock['max_error_ns'] for _,hi in errors.values())
                server.extend(found)
            observed=histogram(p,'mimir-live-counts',scope);logname='cpp-component-log';expected_logs=1
        assert all(x['ros2_runtime']==runtime and x['ros2_boundary']==boundary for x,_ in observed)
        assert dict((x['ros2_kind'],n) for x,n in observed)==counts
        assert set(status['export_origins'].values())=={'http://127.0.0.1:4318'}
        assert all(d['rejected_items']==d['unconfirmed_items']==d['queue_dropped_items']==0 for d in status['export'].values())
        logs=query(p,logname)['data']['result']; assert all(l['stream']['ros2_scope']==scope for l in logs)
        messages=[v[1] for l in logs for v in l['values']]
        assert len(messages)==expected_logs
        assert all(v==('wheel smoke tick received' if language=='python' else 'Instantiate class: rclcpp_components::NodeFactoryTemplate<wheel::BoundaryProbe>') for v in messages)
        point,=histogram(p,'client-rtt-count',scope); assert point[0]['ros2_service']==service and point[1]==len(windows)
        clients=spans(p,'client-rtt-traces',service,len(windows),scope);check_windows(clients,windows)
        assert all(s['attributes'].get('kind')=='client' and s['attributes'].get('ros2.service')==service for s in clients)
        assert {s['trace_id'] for s in server}.isdisjoint({s['trace_id'] for s in clients})
        summary[language]={'scope':scope,'callback_histogram':counts,'client_round_trips':clients,'callback_spans':server,'loki_messages':messages}
    return summary


if __name__=='__main__':
    if not __debug__:
        raise RuntimeError('enable assertions for verification')
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('directory',type=Path);parser.add_argument('--out',required=True,type=Path)
    parser.add_argument('--language',choices=('python','cpp'),help='score one language independently')
    parser.add_argument('--release-dir',type=Path,help='also verify sealed archive members and the five live image digests')
    args=parser.parse_args(); languages=(args.language,) if args.language else ('python','cpp')
    result=verify(args.directory,languages)
    if args.release_dir:
        result.update(check_archives(args.directory,args.release_dir,languages))
    with args.out.open('x') as file:
        json.dump(result,file,indent=2);file.write('\n')
