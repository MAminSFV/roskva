# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import ComposableNodeContainer
from launch_ros.descriptions import ComposableNode
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    intra = ParameterValue(LaunchConfiguration("intra"), value_type=bool)
    components = [
        ComposableNode(
            package="roskva_wheel_components",
            plugin=f"wheel::{kind}",
            extra_arguments=[{"use_intra_process_comms": intra}],
        )
        for kind in ("Controller", "Source")
    ]
    return LaunchDescription([
        DeclareLaunchArgument("intra", default_value="true"),
        DeclareLaunchArgument("executor", default_value="single-threaded"),
        ComposableNodeContainer(
            package="rclcpp_components",
            executable="component_container",
            namespace="",
            name="wheel_container",
            arguments=["--executor-type", LaunchConfiguration("executor")],
            composable_node_descriptions=components,
            output="screen",
        ),
    ])
