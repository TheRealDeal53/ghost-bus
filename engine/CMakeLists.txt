cmake_minimum_required(VERSION 3.20)
project(ghostdb VERSION 0.1.0 LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

option(GHOSTDB_SANITIZE "Build with AddressSanitizer + UBSan" OFF)
option(GHOSTDB_NATIVE "Tune for the build machine's CPU" ON)

include(CheckCXXCompilerFlag)
add_compile_options(-Wall -Wextra -Wno-unused-parameter)
if(GHOSTDB_NATIVE)
  check_cxx_compiler_flag(-mcpu=native HAS_MCPU_NATIVE)
  check_cxx_compiler_flag(-march=native HAS_MARCH_NATIVE)
  if(HAS_MCPU_NATIVE AND CMAKE_SYSTEM_PROCESSOR MATCHES "arm64|aarch64")
    add_compile_options(-mcpu=native)
  elseif(HAS_MARCH_NATIVE)
    add_compile_options(-march=native)
  endif()
endif()
if(GHOSTDB_SANITIZE)
  add_compile_options(-fsanitize=address,undefined -fno-omit-frame-pointer -g)
  add_link_options(-fsanitize=address,undefined)
endif()

find_package(Threads REQUIRED)

add_library(ghostdb_core STATIC
  src/codecs.cpp src/simd.cpp src/thread_pool.cpp src/block.cpp src/table.cpp
  src/parser.cpp src/planner.cpp src/executor.cpp src/jit.cpp)
target_include_directories(ghostdb_core PUBLIC include)
target_link_libraries(ghostdb_core PUBLIC Threads::Threads ${CMAKE_DL_LIBS})

# Shared library with the C API (loaded by the Python client via ctypes).
add_library(ghostdb SHARED src/capi.cpp)
target_link_libraries(ghostdb PRIVATE ghostdb_core)
target_include_directories(ghostdb PUBLIC include)

add_executable(ghostdb_cli tools/cli.cpp)
set_target_properties(ghostdb_cli PROPERTIES OUTPUT_NAME ghostdb_shell)
target_link_libraries(ghostdb_cli PRIVATE ghostdb_core)

add_executable(ghostdb_bench tools/bench.cpp)
target_link_libraries(ghostdb_bench PRIVATE ghostdb_core)

enable_testing()
add_executable(ghostdb_tests tests/test_main.cpp)
target_link_libraries(ghostdb_tests PRIVATE ghostdb_core)
add_test(NAME ghostdb_tests COMMAND ghostdb_tests)

# Same suite under GoogleTest (one TEST per area), when GoogleTest is installed.
find_package(GTest QUIET)
if(GTest_FOUND)
  add_executable(ghostdb_gtest tests/test_main.cpp)
  target_compile_definitions(ghostdb_gtest PRIVATE GHOSTDB_GTEST)
  target_link_libraries(ghostdb_gtest PRIVATE ghostdb_core GTest::gtest_main)
  include(GoogleTest)
  gtest_discover_tests(ghostdb_gtest DISCOVERY_TIMEOUT 60)
endif()
