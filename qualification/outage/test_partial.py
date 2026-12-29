# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""A correct total cannot mask a wrong signal or an impossible acknowledgement."""
import base64
import json
from pathlib import Path
import tempfile
import unittest

from opentelemetry.proto.collector.logs.v1 import logs_service_pb2 as logs
from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2 as metrics
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2 as traces

from partial import audit


def write_control(folder):
    """Synthetic OTLP with the partial, impossible and restored acknowledgements of the trial."""
    def packet(signal, request, reply):
        return json.dumps({"path": "/v1/" + signal,
                           "body": base64.b64encode(request.SerializeToString()).decode(),
                           "reply": base64.b64encode(reply.SerializeToString()).decode()})

    rows = []
    for index, phase in enumerate(("partial", "invalid", "restored")):
        log = logs.ExportLogsServiceRequest()
        trace = traces.ExportTraceServiceRequest()
        metric = metrics.ExportMetricsServiceRequest()
        lr, tr, mr = log.resource_logs.add(), trace.resource_spans.add(), metric.resource_metrics.add()
        for resource in (lr, tr, mr):
            resource.resource.attributes.add(key="ros2.scope").value.string_value = "partial-trial"
        records = lr.scope_logs.add().log_records
        spans = tr.scope_spans.add().spans
        for i in range(4):
            records.add().body.string_value = f"{phase}-{i}"
            span = spans.add(name="ros2.callback.invoke")
            span.attributes.add(key="ros2.invocation").value.string_value = str(4 * index + i + 1)
            span.attributes.add(key="ros2.entity").value.string_value = phase + "#1"

        points = mr.scope_metrics.add().metrics
        for name, value in (("ros2.graph.nodes", 10 + index), ("ros2.graph.publishers", 1),
                            ("ros2.graph.subscriptions", 1), ("ros2.collection.series_overflow", 0)):
            points.add(name=name).gauge.data_points.add(as_int=value)
        count = 4 * (index + 1)
        points.add(name="ros2.callback.duration").histogram.data_points.add(count=count, bucket_counts=[count])
        for reason, value in (("export_partial", 6), ("export_failed", 14))[:index]:
            point = points.add(name="ros2.collection.events").sum.data_points.add(as_int=value)
            point.attributes.add(key="reason").value.string_value = reason

        # The invalid reply rejects one more item than was offered on each route.
        log_ack = logs.ExportLogsServiceResponse()
        trace_ack = traces.ExportTraceServiceResponse()
        metric_ack = metrics.ExportMetricsServiceResponse()
        if phase != "restored":
            log_ack.partial_success.rejected_log_records = (1, 5)[index]
            trace_ack.partial_success.rejected_spans = (2, 5)[index]
            metric_ack.partial_success.rejected_data_points = (3, 7)[index]
        rows.extend((packet("logs", log, log_ack), packet("traces", trace, trace_ack),
                     packet("metrics", metric, metric_ack)))
    (folder / "wire.ndjson").write_text("\n".join(rows) + "\n")
    status = {"collection_events": {"export_partial": 6, "export_failed": 14}, "export": {}}
    for name, rejected, unconfirmed in (("logs", 1, 4), ("traces", 2, 4), ("metrics", 3, 6)):
        status["export"][name] = dict(rejected_items=rejected, unconfirmed_items=unconfirmed,
                                      last_result="accepted", queue_dropped_items=0)
    (folder / "status.json").write_text(json.dumps(status))


class PartialAccounting(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.case = Path(self.temp.name)
        write_control(self.case)
        result = audit(self.case)
        self.assertEqual(result["exported_health"], {"export_partial": 6, "export_failed": 14})
        self.assertEqual(result["unconfirmed"], {"logs": 4, "metrics": 6, "traces": 4})

    def test_swapped_signal_counts(self):
        file = self.case / 'status.json'
        snapshot = json.loads(file.read_bytes())
        for name, value in [('logs', 2), ('traces', 1)]:
            snapshot['export'][name]['rejected_items'] = value
        file.write_text(json.dumps(snapshot))
        with self.assertRaises(AssertionError):
            audit(self.case)

    def test_repeated_partial_request(self):
        file = self.case / 'wire.ndjson'
        requests = file.read_text().splitlines()
        partial_log = next(raw for raw in requests if json.loads(raw)['path'] == '/v1/logs' and json.loads(raw)['reply'])
        with file.open('a') as stream:
            stream.write(partial_log + '\n')
        with self.assertRaisesRegex(AssertionError, 'duplicate OTLP submission'):
            audit(self.case)
