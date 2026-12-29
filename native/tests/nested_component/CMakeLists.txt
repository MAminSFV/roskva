# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
cmake_minimum_required(VERSION 3.20)
project(roskva_nested_component LANGUAGES CXX)

find_package(ament_cmake REQUIRED)
find_package(rclcpp REQUIRED)
find_package(rclcpp_components REQUIRED)
find_package(std_srvs REQUIRED)

add_library(nested_component SHARED src/nested.cpp)
target_compile_features(nested_component PUBLIC cxx_std_20)
target_include_directories(nested_component PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/../../wheel_components/src")
target_link_libraries(nested_component PRIVATE
  rclcpp::rclcpp rclcpp_components::component ${std_srvs_TARGETS})
rclcpp_components_register_nodes(nested_component "wheel::NestedProbe")
install(TARGETS nested_component ARCHIVE DESTINATION lib LIBRARY DESTINATION lib RUNTIME DESTINATION bin)
ament_package()
