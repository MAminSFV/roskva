# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
cmake_minimum_required(VERSION 3.20)
project(roskva_wheel_components LANGUAGES CXX)

find_package(ament_cmake REQUIRED)
find_package(rclcpp REQUIRED)
find_package(rclcpp_components REQUIRED)
find_package(statistics_msgs REQUIRED)
find_package(std_msgs REQUIRED)
find_package(std_srvs REQUIRED)

add_library(wheel_components SHARED src/wheel.cpp src/boundary_probe.cpp)
target_compile_features(wheel_components PUBLIC cxx_std_20)
target_link_libraries(wheel_components PRIVATE
  rclcpp::rclcpp rclcpp_components::component
  ${statistics_msgs_TARGETS} ${std_msgs_TARGETS} ${std_srvs_TARGETS})
rclcpp_components_register_nodes(wheel_components "wheel::Source" "wheel::Controller" "wheel::BoundaryProbe")
install(TARGETS wheel_components ARCHIVE DESTINATION lib LIBRARY DESTINATION lib RUNTIME DESTINATION bin)
install(DIRECTORY launch DESTINATION share/${PROJECT_NAME})
ament_package()
