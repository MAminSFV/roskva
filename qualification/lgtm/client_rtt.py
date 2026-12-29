# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Independently query a scoped service histogram and match Tempo CLIENT spans to real calls."""
import json


def check_client_round_trips(queries, scope, instance, service, windows):
    if not windows:
        raise ValueError('service client witness has no calls')
    labels={'ros2_scope':scope,'instance':instance,'ros2_service':service}
    selector=','.join(key+'='+json.dumps(value) for key,value in labels.items())
    def histogram(data):
        points=data['data']['result']
        assert len(points)==1 and int(points[0]['value'][1])==len(windows)
    queries.require('client-rtt-count','mimir/api/v1/query',{'query':'ros2_service_round_trip_duration_count{'+selector+'}'},histogram)
    matches=[]
    def trace_rows(data):
        rows=[]
        for item in data.get('traces',[]):
            span,=item['spanSet']['spans']
            assert item['rootServiceName']=='roskva-agent' and item['rootTraceName']==span['name']==service
            start=int(span['startTimeUnixNano'])
            rows.append({'start_ns':start,'end_ns':start+int(span['durationNanos']),
                         'trace_id':item['traceID'].zfill(32),'span_id':span['spanID'].zfill(16)})
        rows.sort(key=lambda row:row['start_ns'])
        assert len(rows)==len(windows)==len({r['trace_id'] for r in rows})==len({r['span_id'] for r in rows})
        for row,w in zip(rows,windows,strict=True):
            assert int(row['trace_id'],16) and int(row['span_id'],16)
            assert w['begin_ns']<=row['start_ns']<=row['end_ns']<=w['end_ns'],(w,row)
        matches[:]=rows
    expression=('{resource.ros2.scope = '+json.dumps(scope)+' && resource.service.instance.id = '+json.dumps(instance)
                +' && kind = client && name = '+json.dumps(service)+' && span.ros2.service = '+json.dumps(service)+'}')
    queries.require('client-rtt-traces','tempo/api/search',{'q':expression,'start':windows[0]['begin_ns']//10**9-2,
                    'end':windows[-1]['end_ns']//10**9+3,'limit':30},trace_rows)
    return matches
