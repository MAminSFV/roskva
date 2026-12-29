# ROS 2 Lyrical C++ companion for RoboStack Cyclone DDS on ARM64

This private provider targets the stock component container, rclcpp, OS userland and glibc interpreter identified in `profile.json`. The profile names the tested kernel and RMW. Each archive targets one userland. Start the agent, activate the matching locked RoboStack environment, retain its enclave credentials, and invoke the launcher from this extracted directory. The agent needs the same loopback port and token as the launcher.

```sh
env RMW_IMPLEMENTATION=rmw_cyclonedds_cpp \
  ROS_SECURITY_ENABLE=true ROS_SECURITY_STRATEGY=Enforce \
  ROS_DOMAIN_ID="$DOMAIN" ROS_SECURITY_KEYSTORE="$KEYSTORE" \
  ROSKVA_TOKEN="$TOKEN" ROSKVA_PORT="$PORT" \
  python launch_profile.py run --strict -- --executor-type single-threaded \
    --ros-args --enclave "$ENCLAVE"
```

The standard multi-threaded executor uses `--executor-type multi-threaded`. Use an extraction path without whitespace, colons or dollar signs, as glibc's per-exec `--preload` uses those characters for its own syntax. The shipped executable, stock rclcpp and prebuilt components stay installed. To roll back on the same secured DDS deployment, stop the traced container and use the ordinary stock `component_container` command with its original arguments and security environment. The preceding Fast DDS companion remains separately available for its matching runtime. The source campaign, signed publisher/reader controls, timing limits and installation receipts live in the project's `verification/evidence` tree. This companion is a qualification candidate.
