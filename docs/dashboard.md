# Grafana and the Nav2 demo

Use the [local dashboard](../GETTING_STARTED.md#local-grafana) on a private test machine. Grafana allows anonymous access on loopback. Pick a unique scope, select the run's time range and check the latest timestamp. Old readings can remain visible after observation stops.

The [collector](../deployment/collector.yaml) routes metrics to Mimir, logs to Loki and traces to Tempo. Use the [dashboard](../deployment/grafana/dashboards/ros2.json) to compare graph counts, receipt rates and topic coverage. A short run may have totals before a rate panel has enough samples.

## Investigate a missing planner

Use an isolated ROS domain and replace the example names with ones from `./roskva preview --list`. The [sample profile](proposals/navigation.yaml) enables selected warning logs. Review the logger and topic rules first. From a built checkout, run these commands.

```bash
./roskva config validate docs/proposals/navigation.yaml
./roskva preview --config docs/proposals/navigation.yaml --seconds 5
./roskva dashboard up
export ROSKVA_SCOPE=robot1-navigation
./roskva observe --local --config docs/proposals/navigation.yaml
```

1. Open the observer's printed [scope link](http://127.0.0.1:3000/d/ros2-observation?var-scope=robot1-navigation). Check **Observer data** and **Last poll age** before judging a fault. A failed discovery attempt can be recent. **Graph unavailable** means you have no current evidence about the selected names.
2. Set **Namespace** to `/robot1`. A stable **Domain · visible nodes** total can hide the loss of one name when another participant joins. **Deferred nodes** counts excess matches across the scope. A positive value means the observer could not admit every matched name.
3. In **Selected nodes**, find the planner, read its instance count and last sighting, then click the name. Follow **Node presence** from Visible through Pending and Missing to Visible again. Each lane represents a name within a run. A duplicate name may still be visible after one participant leaves. A returning name proves rediscovery only.
4. Drag over the transition to zoom. The cards and table now refer to the end of the zoomed range. Select both `/robot1/nav/plan` and `/robot1/scan` under **Topic**. Compare matched and visible publishers, coverage, receipt age, rate and the 95th percentile of receipt gaps. If scan receipts continue and plan publishers fall to zero, investigate plan delivery. A quiet plan topic between requests can be normal. No new gaps are observed during silence.
5. Compare the same window in **ROS logs**. Copy an exact logger from a line, type it into **Logger** and press Enter. Select **WARN**, **ERROR** and **FATAL** to include warnings and higher levels. Expand a line for its metadata. Correlation in time does not establish ownership or cause.
6. Return **Node** and **Topic** to **All** and restore the last 15 minutes. Stop the observer. At the default polling interval, the state becomes stale after nine seconds, visible at the next refresh. Older evidence eventually drops out of the backend lookback. Widen the time window to inspect its history.

The name lists load when you open the dashboard or change the parent selection. To see newly discovered options, reload the page or enter a full name directly. A stored filter can legitimately have no matches.

**Logs disabled** describes the profile at the range end. **No matching logs received** describes the stored lines in the entire range. An earlier warning can remain visible after collection stops. **Observer data stale** means the current forwarding policy is unknown. Log decisions show estimated increases at the observer. The unclassified count is part of filtered. Counter increases require a baseline and may differ from delivered log lines. Lowering a display filter cannot recover discarded messages.

For an unprofiled run, use the domain, topic and log panels directly. No recent profile or node samples is expected. The [control contract](observation-profiles.md#m4-grafana-workflow) explains which panels change with each selection.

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
