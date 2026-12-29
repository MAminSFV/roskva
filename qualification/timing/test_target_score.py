# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Regression checks using a retained real-host fixture and intentionally invalid copies."""
import base64
import hashlib
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
CONTROL = HERE / 'fixtures/vm-score-inputs.tar.gz'
try:
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    from target_score import COUNTERS, REGIME_BUDGETS, ROLES, TimerSpan, score_campaign, timer_durations, validate
except ImportError:
    ExportMetricsServiceRequest = None


@unittest.skipUnless(ExportMetricsServiceRequest is not None, 'requires opentelemetry-proto')
class TargetScore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = tempfile.TemporaryDirectory()
        root = Path(cls.data.name)
        # Extract regular JSON/NDJSON files from the immutable, captured control. Never execute its contents.
        with tarfile.open(CONTROL) as archive:
            for member in archive.getmembers():
                name = Path(member.name)
                if (member.isfile() and name.parts[0] == 'campaign' and '..' not in name.parts
                        and name.suffix in ('.json', '.ndjson')):
                    dest = root / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(archive.extractfile(member).read())
        cls.root = root / 'campaign'

    @classmethod
    def tearDownClass(cls):
        cls.data.cleanup()

    def change(self, path, data):
        old = path.read_bytes()
        self.addCleanup(path.write_bytes, old)
        path.write_bytes(data)

    def test_real_data_and_page_disagreement(self):
        result = score_campaign(self.root)
        self.assertTrue(result['measurement_complete'])
        self.assertFalse(result['eligible_target'])
        self.assertEqual(result['qualification_verdict'], 'fail')
        self.assertEqual(result['budget_status'], 'unscored')
        for name, row in result['cases'].items():
            if name.endswith('-callback'):
                self.assertEqual(row['functional_issues'], ['exported timer duration differs from independent witness'])
            else:
                self.assertEqual(row['functional_issues'], [])
        rows = [json.loads(x)['roles']['wheel'] for x in (self.root / 'r01-healthy-selected/samples.ndjson').read_text().splitlines()]
        self.assertTrue(any(r['rss_bytes'] > r['peak_rss_bytes'] for r in rows))

    def test_archived_control_still_requires_its_recorded_agent_digest(self):
        path = self.root / 'manifest.json'
        manifest = json.loads(path.read_bytes())
        self.assertEqual(manifest['schema'], 1)
        key, = manifest['product_member_hashes']
        manifest['product_member_hashes'][key] = '0' * 64
        self.change(path, json.dumps(manifest).encode())
        result = score_campaign(self.root)
        self.assertFalse(result['measurement_complete'])
        for row in result['cases'].values():
            self.assertIn('sampled product fingerprint differs', row['functional_issues'])

    def test_campaign_schema_selects_the_recorded_agent_without_fallback(self):
        from target_score import verify_product

        control = json.loads((self.root / 'manifest.json').read_bytes())
        archived, = control['product_member_hashes']
        current = 'roskva-agent'
        self.assertNotEqual(archived, current)
        measured = {'agent': 'a' * 64, 'gateway': 'b' * 64}
        for schema in (1, 2, 3, 4):
            with self.subTest(schema=schema):
                expected, other = (archived, current) if schema < 4 else (current, archived)
                members = {expected: measured['agent']}
                manifest = dict(schema=schema, product_member_hashes=members, gateway_sha256=measured['gateway'])
                verify_product(measured, manifest)
                members.update({expected: '0' * 64, other: measured['agent']})
                with self.assertRaisesRegex(ValueError, 'sampled product fingerprint differs'):
                    verify_product(measured, manifest)

    def test_swapped_callback_durations_defeat_count_and_sum_checks(self):
        path = self.root / 'r01-healthy-callback'
        witness = json.loads((path / 'witness.json').read_bytes())
        rows = witness['rows'] + witness['outside_window_rows']
        wire = path / 'otlp.ndjson'
        packets = [json.loads(line) for line in wire.read_text().splitlines()]
        trace_requests = []
        candidates = []
        for packet in packets:
            if packet['path'] != '/v1/traces' or packet['status'] != 200:
                continue
            request = ExportTraceServiceRequest.FromString(base64.b64decode(packet['protobuf_base64']))
            trace_requests.append((packet, request))
            for resource in request.resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        number = int(next(a.value.string_value for a in span.attributes if a.key == 'ros2.invocation'))
                        duration = span.end_time_unix_nano - span.start_time_unix_nano
                        _, start, end = rows[number - 1]
                        if abs(duration - (end - start)) < 100_000:
                            candidates.append((duration, number, span))
        shortest = min(candidates, key=lambda row: row[0])
        longest = max(candidates, key=lambda row: row[0])
        self.assertGreater(longest[0] - shortest[0], 400_000)
        shortest[2].end_time_unix_nano = shortest[2].start_time_unix_nano + longest[0]
        longest[2].end_time_unix_nano = longest[2].start_time_unix_nano + shortest[0]
        for packet, request in trace_requests:
            packet['protobuf_base64'] = base64.b64encode(request.SerializeToString()).decode()
        self.change(wire, '\n'.join(map(json.dumps, packets)).encode())
        case = score_campaign(self.root)['cases'][path.name]
        audit = case['signals']['timer_durations']
        self.assertEqual(audit['witnessed'], audit['matched'])
        self.assertEqual(case['signals']['timer_histogram_count'], audit['matched'])
        self.assertNotIn('healthy timer histogram sum differs from trace durations', case['functional_issues'])
        failures = {row['invocation'] for row in audit['outliers']}
        self.assertTrue({shortest[1], longest[1]} <= failures)

    def test_misbucketed_timer_preserves_count_and_sum(self):
        path = self.root / 'r01-healthy-callback'
        wire = path / 'otlp.ndjson'
        packets = [json.loads(line) for line in wire.read_text().splitlines()]
        changed = 0
        for packet in packets:
            if packet['path'] != '/v1/metrics' or packet['status'] != 200:
                continue
            request = ExportMetricsServiceRequest.FromString(base64.b64decode(packet['protobuf_base64']))
            for resource in request.resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name != 'ros2.callback.duration':
                            continue
                        for point in metric.histogram.data_points:
                            i = next(i for i, n in enumerate(point.bucket_counts) if n)
                            point.bucket_counts[i] -= 1
                            point.bucket_counts[(i + 1) % len(point.bucket_counts)] += 1
                            changed += 1
            packet['protobuf_base64'] = base64.b64encode(request.SerializeToString()).decode()
        self.assertGreater(changed, 0)
        self.change(wire, '\n'.join(map(json.dumps, packets)).encode())
        case = score_campaign(self.root)['cases'][path.name]
        self.assertIn('healthy timer histogram buckets differ from trace durations', case['functional_issues'])
        self.assertNotIn('healthy timer histogram sum differs from trace durations', case['functional_issues'])

    def test_sparse_guard_invocation_uses_its_own_witness(self):
        witness = {"rows": [[1, 1, 1000001], [1000002, 1000002, 1100002]],
                   "outside_window_rows": [[1200000, 1200000, 1200003]]}
        span = TimerSpan(3, "wheel", "timer#1", 10, 13, 99)
        result = timer_durations([span], witness)
        self.assertEqual((result["matched"], result["missing"], result["max_error_ns"]), (1, 2, 0))
        with self.assertRaisesRegex(ValueError, "no workload witness"):
            timer_durations([TimerSpan(4, "wheel", "timer#1", 10, 13, 99)], witness)

    def test_callable_boundary_with_export_loss_and_guard(self):
        wheel = {"rows": [[1, 100, 200], [2, 400, 500]], "outside_window_rows": [[3, 900, 901]]}
        spans = [TimerSpan(3, "wheel", "timer#1", 10, 15, 99),
                 TimerSpan(1, "wheel", "timer#1", 10, 400110, 99)]
        result = timer_durations(spans, wheel, [400100, 150, 5])
        self.assertEqual((result["matched"], result["missing"], result["max_error_ns"]), (2, 1, 0))
        self.assertEqual(timer_durations(spans, wheel)["outliers"][0]["invocation"], 1)
        spans[1] = TimerSpan(1, "wheel", "timer#1", 10, 110, 99)
        self.assertEqual(timer_durations(spans, wheel, [400100, 150, 5])["outliers"][0]["invocation"], 1)

    def test_stale_selected_recovery(self):
        path = self.root / 'r01-outage-selected'
        restore = json.loads((path / 'phases.json').read_text())['restored']['steady_ns']
        prior = sum(start <= restore for _, start, _ in json.loads((path / 'witness.json').read_text())['rows'])
        wire = path / 'otlp.ndjson'
        packets = [json.loads(line) for line in wire.read_text().splitlines()]
        changed = 0
        for packet in packets:
            if packet['path'] != '/v1/metrics' or packet['status'] != 200 or packet['ended_ns'] < restore:
                continue
            request = ExportMetricsServiceRequest.FromString(base64.b64decode(packet['protobuf_base64']))
            for res in request.resource_metrics:
                for scope in res.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == 'ros2.topic.observed.messages':
                            for point in metric.sum.data_points:
                                if point.as_int > prior:
                                    changed += 1
                                    point.as_int = prior
            packet['protobuf_base64'] = base64.b64encode(request.SerializeToString()).decode()
        self.assertGreater(changed, 0)
        self.change(wire, '\n'.join(json.dumps(p) for p in packets).encode())
        result = score_campaign(self.root)['cases'][path.name]
        self.assertIn('missing fresh post-restoration transport or mode-specific signal', result['functional_issues'])

    def test_malformed_wire_is_a_case_failure(self):
        path = self.root / 'r01-healthy-callback/otlp.ndjson'
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[0]['protobuf_base64'] = '/w=='
        self.change(path, '\n'.join(map(json.dumps, rows)).encode())
        self.assertEqual(score_campaign(self.root)['cases'][path.parent.name]['measurement'], 'incomplete')

    def test_budgets_are_required_and_enforced(self):
        # Zero is an intentionally impossible test fixture. These ceilings have no deployment standing.
        path = self.root / 'plan.json'
        plan = json.loads(path.read_bytes())
        plan['budgets'] = dict.fromkeys(REGIME_BUDGETS, 0)
        for key in ('cpu_percent_one_core', 'peak_rss_bytes'):
            plan['budgets'][key] = dict.fromkeys(ROLES, 0)
        limits = json.loads((self.root / 'wheel-limits.json').read_text())
        with self.assertRaises(ValueError):
            validate(plan, limits)
        plan['budgets']['interfaces'] = {'lo': dict.fromkeys(COUNTERS, 0)}
        self.change(path, json.dumps(plan).encode())
        manifest_path = self.root / 'manifest.json'
        manifest = json.loads(manifest_path.read_bytes())
        manifest['plan_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.change(manifest_path, json.dumps(manifest).encode())
        result = score_campaign(self.root)
        failures = result['cases']['r01-outage-selected']['budget_issues']
        for key in ('gateway.peak_rss_bytes', 'lo.rx_packets', 'recovery_ms', 'p99_callback_us', 'upstream_body_bytes'):
            self.assertIn(key, failures)
        self.assertFalse(result['eligible_target'])
