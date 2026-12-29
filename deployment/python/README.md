# Roskva

Observe a ROS 2 Lyrical domain and export telemetry over OTLP/HTTP.
The Linux AMD64 and ARM64 wheels include the Rust agent, Python CLI, ROS
adapters, launch profiles and offline guide. You do not need a Rust toolchain.

Use Ubuntu 26.04 with ROS 2 Lyrical, rclpy and ros2launch installed.
Source your ROS environment and use its system Python in a virtual environment
with system site packages enabled. After installation run `roskva doctor`,
`roskva preview` and `roskva guide`. Start with observation only.
Timing qualification depends on the exact runtime and deployment.
