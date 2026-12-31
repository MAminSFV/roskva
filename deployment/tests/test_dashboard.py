# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Portable checks of the JSON contract loaded by Grafana and installed operators."""
import copy
import json
from pathlib import Path
import re
import unittest

from ruamel.yaml import YAML

from deployment import check, inventory

ROOT = Path(__file__).resolve().parents[2]
GRAFANA = ROOT / "deployment/grafana"


def provisioning(kind):
    return YAML(typ="safe", pure=True).load(GRAFANA / f"provisioning/{kind}/ros2.yaml")


def state_labels(field):
    return {int(code): entry["text"] for code, entry in field[0]["options"].items()}


class DashboardContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dashboard = json.loads((GRAFANA / "dashboards/ros2.json").read_bytes())
        cls.panels = {p["id"]: p for p in cls.dashboard["panels"]}
        cls.controls = {v["name"]: v for v in cls.dashboard["templating"]["list"]}

    def test_provisioning_sources_scope_links_alerts_and_layout(self):
        self.assertEqual(self.dashboard["uid"], "ros2-observation")
        self.assertEqual(self.dashboard["time"], {"from": "now-15m", "to": "now"})
        self.assertEqual(len(self.panels), len(self.dashboard["panels"]))
        self.assertTrue(set(range(1, 18)).issubset(self.panels))
        uids = {s["uid"] for s in provisioning("datasources")["datasources"]}
        provider, = provisioning("dashboards")["providers"]
        self.assertIn(provider["options"]["path"] + "/ros2.json:ro",
                      (ROOT / "deployment/compose.yaml").read_text())
        occupied = set()
        for panel in self.panels.values():
            self.assertIn(panel["datasource"]["uid"], uids)
            position = panel["gridPos"]
            end = position["x"] + position["w"]
            self.assertLessEqual(end, 24)
            for x in range(position["x"], end):
                for y in range(position["y"], position["y"] + position["h"]):
                    self.assertNotIn((x, y), occupied)
                    occupied.add((x, y))
        for group in provisioning("alerting")["groups"]:
            for rule in group["rules"]:
                link = rule["annotations"]
                self.assertEqual(link["__dashboardUid__"], self.dashboard["uid"])
                self.assertIn(int(link["__panelId__"]), self.panels)

    def test_controls_narrow_only_their_own_signals(self):
        self.assertEqual(list(self.controls), ["scope", "namespace", "node", "topic", "logger", "severity"])
        for variable in self.controls.values():
            self.assertTrue(variable["multi"] and variable["includeAll"])
            self.assertEqual(variable["current"]["value"], "$__all")
            if variable["type"] == "query":
                # Grafana 12.1 otherwise resets an absent bookmark to All on a time tick.
                self.assertTrue(variable["allowCustomValue"])
                self.assertEqual(variable["refresh"], 1)
        self.assertEqual(self.controls["logger"]["type"], "custom")
        self.assertTrue(self.controls["logger"]["allowCustomValue"])
        for name in ("node", "topic"):
            definition = self.controls[name]["definition"]
            self.assertIn('${scope}', definition)
            self.assertIn('${namespace}/.+', definition)
        for number, panel in self.panels.items():
            expected = {"scope"}
            if number in (20, 21, 22):
                expected.update(("node", "namespace"))
            if number in (2, 6, 12, 23, 24):
                expected.update(("topic", "namespace"))
            if number in (7, 28):
                expected.update(("logger", "severity"))
            for target in panel["targets"]:
                with self.subTest(panel=number, ref=target["refId"]):
                    expr = target.get("expr", target.get("query"))
                    self.assertNotIn(":raw", expr)
                    self.assertEqual(set(re.findall(r"\$\{(\w+)(?::regex)?\}", expr)), expected)
                    if number in (7, 28):
                        stream, pipeline = expr.split(" | ", 1)
                        self.assertNotIn("ros2_logger", stream)
                        self.assertIn('ros2_logger=~"${logger}"', pipeline)
                        self.assertIn('severity_text=~"${severity}"', pipeline)

    def test_table_identity_drilldown_and_timeline(self):
        table, timeline = self.panels[21], self.panels[22]
        self.assertEqual(table["type"], "table")
        self.assertEqual(timeline["type"], "state-timeline")
        self.assertTrue(all(t["instant"] and t["format"] == "table" for t in table["targets"]))
        self.assertEqual(table["transformations"][0]["id"], "merge")
        self.assertEqual(table["targets"][0]["expr"], timeline["targets"][0]["expr"])
        self.assertTrue(timeline["targets"][0]["range"])
        self.assertEqual(timeline["targets"][0]["interval"], "1s")
        # A short zoom may have no raw samples while still displaying a
        # presence row from lookback. Check its identity at the range start.
        fallback = timeline["targets"][1]["expr"]
        self.assertIn("absent_over_time(", fallback)
        self.assertIn("unless on ()", fallback)
        self.assertIn("timestamp(ros2_node_presence", fallback)
        self.assertIn("timestamp(ros2_observer_last_poll", fallback)
        self.assertIn("@ start()", fallback)
        defaults = timeline["fieldConfig"]["defaults"]
        self.assertFalse(defaults["custom"]["spanNulls"])
        states = state_labels(defaults["mappings"])
        self.assertEqual(states.pop(-1), "No node samples in range")
        self.assertEqual(states, dict(enumerate(["Unknown", "Waiting", "Visible", "Pending", "Missing", "Stale"])))
        fields = {item["matcher"]["options"]: {p["id"]: p["value"] for p in item["properties"]}
                  for item in table["fieldConfig"]["overrides"]}
        self.assertEqual(state_labels(fields["State"]["mappings"]), states)
        self.assertGreaterEqual(fields["Node"]["custom.width"], 280)
        url = fields["Node"]["links"][0]["url"]
        self.assertIn("/d/ros2-observation/", url)
        self.assertIn("?${__url_time_range}&", url)
        self.assertIn("var-node=${__value.raw:percentencode}", url)
        self.assertEqual(set(re.findall(r"\$\{(\w+):queryparam\}", url)), self.controls.keys() - {"node"})

    def test_log_states_are_distinguishable(self):
        policy = state_labels(self.panels[25]["fieldConfig"]["defaults"]["mappings"])
        count = state_labels(self.panels[28]["fieldConfig"]["defaults"]["mappings"])
        self.assertEqual(policy[-1], "Observer data stale")
        self.assertEqual(policy[0], "Logs disabled")
        self.assertEqual([policy[i] for i in range(10, 51, 10)], ["DEBUG", "INFO", "WARN", "ERROR", "FATAL"])
        self.assertEqual(count[0], "No matching logs received")

    def test_stale_install_is_detected_even_if_uid_has_not_changed(self):
        expected = check.dashboard_contract(self.dashboard)
        old = copy.deepcopy(self.dashboard)
        old["version"] += 1
        self.assertEqual(check.dashboard_contract(old), expected)
        old["panels"][0]["targets"][0]["expr"] = "vector(1)"
        self.assertNotEqual(check.dashboard_contract(old), expected)
        kit = inventory.qualification_sources(ROOT)
        sources = {str(p.relative_to(ROOT)) for p in (ROOT / "examples/grafana").glob("*.rs")}
        self.assertTrue(sources.issubset(inventory.RELEASE_INPUTS))
        self.assertTrue(sources.issubset(kit))
        for gate in ("dashboard_promql", "profile_dashboard"):
            self.assertIn(f"qualification/lgtm/{gate}.py", kit)
