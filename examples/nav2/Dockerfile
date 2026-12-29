# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Lyrical ros-core on Ubuntu 26.04, multi-architecture manifest.
ARG ROS_IMAGE=ros:lyrical-ros-core@sha256:748f9a572881c3af47f2f98750d57c1b548a8a3311a0e52dae8d61deff09820c
FROM ${ROS_IMAGE} AS builder
RUN apt-get update && apt-get install -y --no-install-recommends cargo gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN cargo build --release --locked -j2
COPY deployment ./deployment
COPY roskva_cli ./roskva_cli
COPY adapters ./adapters
COPY observer ./observer
COPY launch ./launch
COPY shared_io ./shared_io
COPY native/launch_profile.py ./native/
COPY examples/nav2 ./examples/nav2
COPY roskva GETTING_STARTED.md LICENSE NOTICE THIRD_PARTY_NOTICES.txt ./
RUN python3 deployment/build_deb.py --output /packages

FROM ${ROS_IMAGE} AS demo
COPY --from=builder /packages/ /packages/
RUN apt-get update && apt-get install -y --no-install-recommends /packages/*.deb \
    ros-lyrical-rmw-fastrtps-cpp ros-lyrical-nav2-planner ros-lyrical-nav2-navfn-planner \
    ros-lyrical-nav2-lifecycle-manager ros-lyrical-tf2-ros \
    && rm -rf /var/lib/apt/lists/*
ENV RMW_IMPLEMENTATION=rmw_fastrtps_cpp
COPY deployment/ros_container_limits.sh /ros_container_limits.sh
RUN bash -ec 'source /ros_container_limits.sh; source /opt/ros/lyrical/setup.bash; roskva doctor --nav2 --launch'
COPY examples/nav2/docker_demo.py /demo.py
CMD ["bash", "-ec", "source /ros_container_limits.sh; exec python3 /demo.py"]
