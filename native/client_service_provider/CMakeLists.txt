# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
cmake_minimum_required(VERSION 3.20)
project(roskva_client_service LANGUAGES C CXX)

find_package(rcl REQUIRED)
find_package(rmw_implementation REQUIRED)
find_package(service_msgs REQUIRED)
find_package(Threads REQUIRED)

file(GENERATE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/client-service-abi.txt" CONTENT
  "$<TARGET_FILE:rcl::rcl>\n$<TARGET_FILE:rmw_implementation::rmw_implementation>\n")

add_library(roskva_client_service SHARED capture.c)
target_compile_features(roskva_client_service PRIVATE c_std_11)
target_compile_options(roskva_client_service PRIVATE -Wall -Wextra)
target_link_libraries(roskva_client_service PRIVATE
  rcl::rcl
  service_msgs::service_msgs__rosidl_generator_c
  Threads::Threads
  ${CMAKE_DL_LIBS})
