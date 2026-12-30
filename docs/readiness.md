# Support and limits

**0.1.0-rc.2 targets supervised evaluation.** Use a test domain on Ubuntu 26.04 with ROS 2 Lyrical, AMD64 or ARM64. This source tree carries no production, real-time or safety guarantee.

## What to evaluate

| Capability | What to check |
|---|---|
| Graph and selected topics | Compare discovery with the application, then check matched writers and fresh receipts. A visible writer can still be unreachable. Subscriptions add traffic. |
| ROS logs | Start with `--no-logs`. Approve the visible log bodies and source locations before exporting them. |
| Service timing | Enable client introspection and verify the clock. A passive reader can miss early events before it matches. The experimental client shim is separate from the operator package. |
| Python callbacks | Check the exact interpreter, rclpy build and middleware with `doctor`. Confirm spans from the intended process. A compatible profile alone cannot establish deadline accuracy. |
| C++ callbacks | Use the separate matched companion. Dispatch can occur even when the user callable is skipped. |
| Resource use and recovery | Check memory headroom, deadlines under load, loss reporting, restart and fresh backend results on the target host. |

Start with the [operator guide](../GETTING_STARTED.md). macOS ARM64 supports portable development checks. Ubuntu 24.04 and other targets in the [engineering requirements](requirements.md) need separate qualification. Test fixtures for other platforms imply no deployment support.

## Release decision

Publishing native packages requires repeatable builds for both CPUs, installation checks, full ROS acceptance across Fast DDS, Cyclone DDS and Zenoh, verified checksums and signed release assets. Installation tests alone cannot establish workload performance.

- **Numbered RCs** require an AI-assisted review of the exact artifacts and explicit maintainer approval. Physical timing qualification is deferred.
- **Stable releases** require an independent signed V5 review on representative hardware, including physical ARM64. Timing claims cover only the reviewed workload and deployments.

See the [release policy](releasing.md#release-policy) for required evidence and the [qualification plan](../qualification/README.md) for broader support. Python wheels, the standalone Cargo crate and signed APT repositories have separate [publication checks](package-ownership.md).
