# Grafana and the Nav2 demo

Use the [local dashboard](../GETTING_STARTED.md#local-grafana) on a private test machine. Grafana allows anonymous access on loopback. Pick a unique scope, select the run's time range and check the latest timestamp. Old readings can remain visible after observation stops.

The [collector](../deployment/collector.yaml) routes metrics to Mimir, logs to Loki and traces to Tempo. Use the [dashboard](../deployment/grafana/dashboards/ros2.json) to compare graph counts, receipt rates and topic coverage. A short run may have totals before a rate panel has enough samples.

## Timer measurements

| Metric | Meaning |
|---|---|
| `ros2.timer.start_delay` | Seconds from scheduled release to measured entry |
| `ros2.timer.release_to_finish` | Start delay plus elapsed callback time |
| `ros2.timer.deadline_checks` | Completions with an explicit budget |
| `ros2.timer.deadline_misses` | Completions strictly over budget |

Compare like boundaries. Python reports invocation and C++ reports dispatch. Histograms include eligible measurements before trace sampling. A missing span alone cannot establish a missed deadline.

The [alert rules](../deployment/grafana/provisioning/alerting/ros2.yaml) check every ten seconds for increasing misses, increasing loss and persistent partial or unavailable topic coverage. Increases need a baseline. Monitor availability separately. The stack has no external notification destination.

## Nav2 demo

On a host with Docker Compose v2 and free ports 3000 and 4318, run `just demo` from the checkout. The [script](../examples/nav2/demo.sh) builds and installs a native package inside a test environment, then prints the dashboard link. Use `./examples/nav2/demo.sh down` to remove the demo stack and its temporary data.

For an installed Lyrical system, use a disposable Fast DDS domain with no robots or discovery bridges. The pilot publishes on `/map` and `/tf_static`. Start the local dashboard first and substitute an unused domain.

```bash
sudo apt install ros-lyrical-nav2-planner ros-lyrical-nav2-navfn-planner ros-lyrical-nav2-lifecycle-manager ros-lyrical-tf2-ros
source /opt/ros/lyrical/setup.bash
roskva doctor --nav2
roskva nav2 --domain 91
```

The planner must find three paths around a wall. The Python client deliberately delays a 50 ms timer past its 20 ms deadline. Check start delay, completion time and the late count. The [pilot check](../examples/nav2/pilot_check.py) compares both span boundaries with independent readings within 250 µs and requires the exact deadline outcome. This exercise cannot establish a robot's timing budget.

See [backend qualification](../qualification/README.md#backend-and-recovery) for delivery and outage tests.
