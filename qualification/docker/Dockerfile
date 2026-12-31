# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Lyrical ros-core multi-architecture index (Ubuntu 26.04).
FROM ros:lyrical-ros-core@sha256:748f9a572881c3af47f2f98750d57c1b548a8a3311a0e52dae8d61deff09820c AS runtime
RUN apt-get update && apt-mark hold ros-lyrical-rclcpp ros-lyrical-rclpy && \
    apt-get install -y --no-install-recommends \
    unzip python3-venv openssl ros-lyrical-example-interfaces ros-lyrical-statistics-msgs \
    ros-lyrical-std-srvs ros-lyrical-rclcpp-components ros-lyrical-sros2 \
    ros-lyrical-rmw-fastrtps-cpp ros-lyrical-rmw-cyclonedds-cpp ros-lyrical-rmw-zenoh-cpp \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv --system-site-packages /opt/witness && \
    /opt/witness/bin/pip install --no-cache-dir opentelemetry-proto==1.45.2
ENV PYTHONDONTWRITEBYTECODE=1
FROM runtime AS rehearsal
RUN apt-get update && apt-get install -y --no-install-recommends \
    ros-lyrical-nav2-planner ros-lyrical-nav2-navfn-planner \
    ros-lyrical-nav2-lifecycle-manager ros-lyrical-tf2-ros \
    && rm -rf /var/lib/apt/lists/*
FROM runtime AS builder
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential git cmake python3-colcon-common-extensions \
    ros-lyrical-ament-cmake-gen-version-h ros-lyrical-ament-cmake-ros \
    && rm -rf /var/lib/apt/lists/*
