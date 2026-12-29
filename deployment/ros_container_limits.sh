#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Source inside disposable ROS containers before loading any ROS library.
# LTTng UST 2.14 allocates a bitmap from the hard NOFILE limit at load time.
# Keep each inherited limit if lower. The soft limit must be reduced first.
ros_nofile_ceiling=1048576
for ros_nofile_flag in -Sn -Hn; do
    ros_nofile_value=$(ulimit "$ros_nofile_flag")
    if [[ $ros_nofile_value == unlimited ]] || (( ros_nofile_value > ros_nofile_ceiling )); then
        ulimit "$ros_nofile_flag" "$ros_nofile_ceiling"
    fi
done
unset ros_nofile_ceiling ros_nofile_flag ros_nofile_value
