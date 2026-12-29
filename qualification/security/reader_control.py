# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check signed reader exclusions against an independently created native DDS reader."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from access import policy_variant


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--domain", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--variant", choices=("literal", "wildcard", "default-deny"), default="literal")
    opts = parser.parse_args()
    if not 0 <= opts.domain <= 230:
        parser.error("choose a valid, isolated ROS domain")
    sys.path.insert(0, str(opts.product_root.resolve(strict=True)))
    from observer.secure_readers import before_participant, reader_denials, _signed_xml
    import rclpy
    from rclpy.utilities import get_rmw_implementation_identifier
    from std_msgs.msg import String

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    declared, effective = "/control_alias", "/access/observer"
    arguments = ["--ros-args", "--enclave", declared, "-r", "/control_alias_topic:=/access/private"]
    report = {"domain": opts.domain, "variant": opts.variant, "base_policy_sha256": digest(opts.policy),
              "module_sha256": digest(opts.product_root / "observer/secure_readers.py"), "checks": {}}
    checks = report["checks"]
    for key in list(os.environ):
        if key.startswith("ROS_SECURITY_"):
            del os.environ[key]
    os.environ.update(ROS_DOMAIN_ID=str(opts.domain), RMW_IMPLEMENTATION="rmw_fastrtps_cpp",
                      ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST")
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "keystore"
        policy = policy_variant(opts.policy, Path(tmp) / "policy.xml", opts.variant)
        report["effective_policy_sha256"] = digest(policy)
        subprocess.run(["ros2", "security", "create_keystore", store], check=True, capture_output=True)
        subprocess.run(["ros2", "security", "generate_artifacts", "-k", store, "-p", policy,
                        "-e", effective], check=True, capture_output=True)
        os.environ.update(ROS_SECURITY_KEYSTORE=str(store), ROS_SECURITY_ENABLE="true",
                          ROS_SECURITY_STRATEGY="Enforce", ROS_SECURITY_ENCLAVE_OVERRIDE=effective)
        files = before_participant(arguments)
        signed = files.root / "permissions.p7s"
        report["signed_permissions_sha256"] = digest(signed)
        report["signed_governance_sha256"] = digest(files.root / "governance.p7s")
        report["certificate_subject"] = subprocess.check_output(
            ["openssl", "x509", "-in", files.root / "cert.pem", "-noout", "-subject", "-nameopt", "RFC2253"],
            text=True).strip()
        with rclpy.init(args=arguments):
            node = rclpy.create_node("reader_control", enable_rosout=False, start_parameter_services=False)
            try:
                rmw = get_rmw_implementation_identifier()
                report["graph_enclaves"] = node.get_node_names_and_namespaces_with_enclaves()
                report["context_domain"] = node.context.get_domain_id()
                report["resolved_topic"] = node.resolve_topic_name("/control_alias_topic")
                denied, state = reader_denials(node, rmw, files, [report["resolved_topic"], "/access/public"])
                checks["declared_graph_and_effective_certificate"] = (
                    [node.get_name(), "/", declared] in [list(x) for x in report["graph_enclaves"]]
                    and report["certificate_subject"] == "subject=CN=" + effective)
                report["staged_exclusions"] = sorted(denied)
                checks["prefilter_skips_private_and_preserves_public"] = (
                    state == "verified_reader_denials" and denied == {report["resolved_topic"]}
                    and report["context_domain"] == opts.domain)
                public = node.create_subscription(String, "/access/public", lambda _: None, 10)
                checks["raw_dds_allowed_public_reader"] = public is not None
                try:
                    node.create_subscription(String, "/control_alias_topic", lambda _: None, 10)
                except Exception as error:
                    report["dds_rejection_type"] = type(error).__name__
                    checks["raw_dds_rejected_private_reader"] = type(error).__name__ == "RCLError"
                else:
                    checks["raw_dds_rejected_private_reader"] = False
                # Only a copy of the public artifacts is corrupted. The actual
                # participant and trust anchors stay valid throughout this test.
                copy = Path(tmp) / "signed-control"
                copy.mkdir()
                shutil.copyfile(files.root / "permissions_ca.cert.pem", copy / "permissions_ca.cert.pem")
                (copy / "permissions.p7s").write_bytes(signed.read_bytes().replace(
                    b"rt/access/public", b"rt/access/tamper"))
                try:
                    _signed_xml(copy, "permissions.p7s")
                except subprocess.CalledProcessError:
                    checks["altered_signed_grant_rejected"] = True
                else:
                    checks["altered_signed_grant_rejected"] = False
                # Same signed bytes, separately generated trust anchor.
                unrelated = Path(tmp) / "unrelated"
                subprocess.run(["ros2", "security", "create_keystore", unrelated], check=True, capture_output=True)
                shutil.copyfile(unrelated / "public/permissions_ca.cert.pem", copy / "permissions_ca.cert.pem")
                shutil.copyfile(signed, copy / "permissions.p7s")
                try:
                    _signed_xml(copy, "permissions.p7s")
                except subprocess.CalledProcessError:
                    checks["wrong_signer_rejected"] = True
                else:
                    checks["wrong_signer_rejected"] = False
            finally:
                node.destroy_node()
    report["verdict"] = "pass" if all(checks.values()) else "fail"
    opts.out.write_text(json.dumps(report, indent=2) + "\n")
    return int(report["verdict"] != "pass")


if __name__ == "__main__":
    sys.exit(main())
