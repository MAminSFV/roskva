# SROS2 reader denials

On the Lyrical Linux Fast DDS profile, the observer can skip a selected reader when its signed policy establishes a denial. Supported cases include a literal or trailing-star denial in the first rule and a selected topic excluded by every subscription criterion in an allow-only grant whose default is `DENY`. A skipped selection emits a name-free health event such as `topic_policy_denied`. Other reader requests still go through the normal DDS interface.

## How the observer identifies a denial

1. Before ROS participant initialization, the observer fingerprints the five public identity and policy files for the configured enclave. Lyrical RCL resolves the optional `ROS_SECURITY_ENCLAVE_OVERRIDE` under the same keystore's `enclaves/` directory. The observer recognizes conventional file-backed enclaves and declines PKCS#11 or CRL configurations. RMW gives PKCS#11 files priority when available. [RCL enclave lookup](https://github.com/ros2/rcl/blob/lyrical/rcl/src/rcl/security.c) · [RMW artifact resolution](https://github.com/ros2/rmw/blob/7.10.2/rmw_security_common/src/security.cpp)
2. After initialization under `Enforce`, the observer checks its uniquely named local node's graph enclave against the declared enclave and gets the active domain from the live context. It verifies the identity certificate against the selected identity CA and checks its subject against the effective enclave. It uses the system OpenSSL 3 CLI at `/usr/bin/openssl` to verify both S/MIME documents with the selected permissions CA as signer. The process checks file identity and modification metadata across initialization and verification. Deploy the keystore as a trusted, stable unit for the participant's lifetime. [Fast DDS participant security properties](https://github.com/ros2/rmw_fastrtps/blob/9.4.10/rmw_fastrtps_shared_cpp/src/participant.cpp) · [Fast DDS signed document verification](https://github.com/eProsima/Fast-DDS/blob/v3.6.2/src/cpp/security/accesscontrol/Permissions.cpp)
3. The supported governance has a single domain, participant authentication and join checks enabled, and one read-controlled topic rule covering `*`. The signed permissions must have one currently valid grant for the certificate subject. Every rule must name the active domain with one exact ID. The observer remaps each request with the live node, including service-event topics and `/rosout`. [SROS2 permissions templates](https://github.com/ros2/sros2/tree/lyrical/sros2/sros2/policy/templates/dds)
4. A leading unconditional deny can exclude an exact DDS `rt/` name or an ASCII ROS prefix with one trailing `*`, such as `rt/access/priv*`. For an allow-only grant with a `DENY` default, every subscription criterion must be provably disjoint from the requested name. ROS service request/reply namespaces and the literal discovery topic are disjoint from ordinary data readers. An uncertain expression in a possible allow defers the decision to the middleware. A later deny after an allow, mixed-domain grants and partition-dependent rules likewise need DDS evaluation. [Linux Fast DDS pattern matching](https://github.com/eProsima/Fast-DDS/blob/v3.6.2/src/cpp/utils/StringMatching.cpp)

## Operational coverage

For an enforced deployment, the observer emits an `observer_security` record at startup. `verified_reader_denials` means the documents and identity qualified for this limited inspection. It can yield zero exclusions. `unavailable` indicates that this prefilter lacked the required evidence. Regular DDS security continues in either case.

Fast DDS can print an endpoint name while rejecting a reader, before the ROS API returns. The installed middleware exposes no public rclpy permission query. Complex patterns such as character classes, interleaved rules, conditional partitions and other unqualified governance profiles can therefore still yield names in the process's combined output. Other RMW implementations and platforms require their own evidence. Sites requiring name confidentiality in these conditions must provision only authorized observation selections or use an independently qualified middleware facility. [Fast DDS reader checks](https://github.com/eProsima/Fast-DDS/blob/v3.6.2/src/cpp/security/accesscontrol/Permissions.cpp#L1111-L1158)

## Reproduction

In an activated Lyrical environment, install the Python dependencies used by the existing OTLP fixture, set `PRODUCT` to an extracted core with executable agent, and use an empty evidence directory. Choose locally unused ROS domains.

```sh
mkdir -p evidence
for variant in literal wildcard default-deny; do
  python verification/security/access.py --product-root "$PRODUCT" --agent "$PRODUCT/roskva-agent" \
    --domain 185 --variant "$variant" --out "evidence/observations-$variant.json" || exit 1
  python verification/security/reader_control.py --product-root "$PRODUCT" \
    --policy verification/security/policy.xml --domain 184 --variant "$variant" \
    --out "evidence/$variant.json" > "evidence/$variant.log" 2>&1 || exit 1
done
python -m unittest observer.test_secure_readers observer.test_observer
```

Each observation trial uses a real publisher and an independent authorized reader to test combined output, OTLP and delivery. A separate reader with the exact same signed enclave first asks DDS directly to create each reader. Its diagnostic is retained independently of the observer's combined output. The remap controls use a declared enclave distinct from the effective certificate and a ROS topic alias. They also verify rejection of signed-content tampering and of an unrelated permissions trust anchor.
