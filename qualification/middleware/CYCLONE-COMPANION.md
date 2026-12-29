# Experimental Cyclone DDS callback companion

This archive selects a private Lyrical rclcpp 32.0.3 library for a single process. Use a profile built for the target Ubuntu 26.04 ARM64 environment with Cyclone DDS. The launcher checks the host, selected RMW and exact stock container, stock library and private library hashes recorded in `profile.json`.

After extracting into a new private directory and sourcing the ordinary ROS environment, use the existing local agent's token and port. Set `BUNDLE` to the extraction directory and launch the stock component container.

```sh
RMW_IMPLEMENTATION=rmw_cyclonedds_cpp python3 "$BUNDLE/launch_profile.py" run --strict -- --executor-type single-threaded
```

To return to stock, stop that container and launch it through your usual ROS command. The provided launcher scopes its loader configuration to the process it starts. A separate native rollback trial confirmed the original library was mapped and the private library was absent. This artifact is intended for reproducible qualification.
