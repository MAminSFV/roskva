# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
from datetime import datetime, timezone
from unittest import TestCase
from xml.etree import ElementTree as ET

from observer.secure_readers import selected_denials


class LiteralDenialEvidence(TestCase):
    def setUp(self):
        self.permissions = ET.fromstring("""<dds><permissions><grant name="/control">
          <subject_name>CN=/control</subject_name>
          <validity><not_before>2025-01-01T00:00:00Z</not_before><not_after>2030-01-01T00:00:00Z</not_after></validity>
          <deny_rule><domains><id>27</id></domains><subscribe><topics>
            <topic>rt/private</topic><topic>rt/private_group/*</topic></topics></subscribe></deny_rule>
          <allow_rule><domains><id>27</id></domains><subscribe><topics><topic>rt/public</topic>
            <topic>rq/*Request</topic><topic>ros_discovery_info</topic></topics></subscribe></allow_rule><default>DENY</default>
          </grant></permissions></dds>""")
        self.governance = ET.fromstring("""<dds><domain_access_rules><domain_rule><domains><id>27</id></domains>
          <allow_unauthenticated_participants>false</allow_unauthenticated_participants>
          <enable_join_access_control>true</enable_join_access_control>
          <topic_access_rules><topic_rule><topic_expression>*</topic_expression>
          <enable_read_access_control>true</enable_read_access_control></topic_rule></topic_access_rules>
          </domain_rule></domain_access_rules></dds>""")
        self.now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.readers = {"/private", "/private_group/id", "/public"}

    def match(self, name="/control", domain=27):
        return selected_denials(self.permissions, self.governance, name, domain, self.now, self.readers)

    def test_leading_literal_and_prefix_rules(self):
        self.assertEqual(self.match(), {"/private", "/private_group/id"})

    def test_expired_not_yet_valid_and_wrong_domain_or_identity(self):
        for name, domain in (("/other", 27), ("/control", 12)):
            with self.subTest(name=name, domain=domain), self.assertRaises(ValueError):
                self.match(name, domain)
        for year in (2020, 2030):
            self.now = datetime(year, 1, 1, tzinfo=timezone.utc)
            with self.subTest(year=year), self.assertRaises(ValueError):
                self.match()

    def test_allow_only_default_and_later_deny(self):
        grant = self.permissions.find(".//grant")
        deny = grant.find("deny_rule")
        grant.remove(deny)
        self.assertEqual(self.match(), {"/private", "/private_group/id"})
        grant.insert(-1, deny)
        with self.assertRaises(ValueError):
            self.match()

    def test_uncertain_allow_pattern_preserves_reader(self):
        grant = self.permissions.find(".//grant")
        grant.remove(grant.find("deny_rule"))
        topics = grant.find("allow_rule/subscribe/topics")
        unknown = ET.SubElement(topics, "topic")
        for pattern in ("rt/p?ivate", "rt/[pq]*", "*", "rt/**"):
            unknown.text = pattern
            with self.subTest(pattern=pattern):
                self.assertFalse(self.match())
        unknown.text = "rt/priv*"
        self.assertFalse(self.match())

    def test_mixed_domain_or_conditional_allow_cannot_prove_default(self):
        grant = self.permissions.find(".//grant")
        grant.remove(grant.find("deny_rule"))
        rule = grant.find("allow_rule")
        rule.find("domains/id").text = "28"
        with self.assertRaises(ValueError):
            self.match()
        rule.find("domains/id").text = "27"
        ET.SubElement(rule.find("subscribe"), "partitions")
        with self.assertRaises(ValueError):
            self.match()

    def test_no_deny_inference_from_partition_or_disjoint_governance(self):
        ET.SubElement(self.permissions.find(".//subscribe"), "partitions")
        with self.assertRaises(ValueError):
            self.match()
        self.governance.find(".//enable_read_access_control").text = "false"
        with self.assertRaises(ValueError):
            self.match()

    def test_ambiguous_grants_and_governance_require_dds(self):
        self.permissions.find("permissions").append(ET.Element("grant"))
        with self.assertRaises(ValueError):
            self.match()
        self.governance.find(".//topic_access_rules").append(ET.Element("topic_rule"))
        with self.assertRaises(ValueError):
            self.match()
