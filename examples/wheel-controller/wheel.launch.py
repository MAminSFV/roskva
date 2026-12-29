# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Ordinary ROS launch file for the wheel example, usable with or without tracing."""
from pathlib import Path
import sys

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, ExecuteProcess
from launch.substitutions import LaunchConfiguration


def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument("namespace", default_value="/toy"),
        ExecuteProcess(
            name="wheel_controller", output="screen",
            cmd=[sys.executable, str(Path(__file__).with_name("controller.py")),
                 "--ros-args", "-r", ["__ns:=", LaunchConfiguration("namespace")]],
        ),
    ])
