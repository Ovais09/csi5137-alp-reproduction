cmake_minimum_required(VERSION 3.22)
project(alp_fusion_reproduction LANGUAGES CXX)

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)
set(CMAKE_INTERPROCEDURAL_OPTIMIZATION OFF)

option(ALP_REPRO_NATIVE "Optimize kernels for the machine performing this build" ON)
option(ALP_REPRO_SANITIZERS "Enable address and undefined-behavior sanitizers" OFF)

if(NOT CMAKE_CXX_COMPILER_ID MATCHES "Clang")
    message(FATAL_ERROR "Use Clang or AppleClang, matching the upstream kernel requirements")
endif()
if(NOT EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/vendor/alp/src/falp.cpp")
    message(FATAL_ERROR "Initialize the source with git submodule update --init --recursive")
endif()

add_library(alp_kernels STATIC
    vendor/alp/src/falp.cpp
    vendor/alp/src/fastlanes_generated_ffor.cpp
    vendor/alp/src/fastlanes_generated_unffor.cpp
    vendor/alp/src/fastlanes_ffor.cpp
    vendor/alp/src/fastlanes_unffor.cpp
)
target_include_directories(alp_kernels PUBLIC vendor/alp/include)
add_library(decode_paths STATIC src/decode_paths.cpp)
target_link_libraries(decode_paths PUBLIC alp_kernels)
target_include_directories(decode_paths PUBLIC src)
add_executable(alp_fusion_bench src/benchmark.cpp)
target_link_libraries(alp_fusion_bench PRIVATE decode_paths)

foreach(target alp_kernels decode_paths alp_fusion_bench)
    target_compile_options(${target} PRIVATE -fno-fast-math -ffp-contract=off)
    if(ALP_REPRO_NATIVE)
        if(CMAKE_SYSTEM_PROCESSOR MATCHES "arm64|aarch64")
            target_compile_options(${target} PRIVATE -mcpu=native)
        else()
            target_compile_options(${target} PRIVATE -march=native)
        endif()
    endif()
    if(ALP_REPRO_SANITIZERS)
        target_compile_options(${target} PRIVATE -O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined)
        target_link_options(${target} PUBLIC -fsanitize=address,undefined)
    endif()
endforeach()
target_compile_options(alp_fusion_bench PRIVATE -Wall -Wextra -Wpedantic)

include(CTest)
if(BUILD_TESTING)
    add_test(NAME decoder_edge_cases COMMAND alp_fusion_bench --self-test)
    add_test(NAME authentic_inputs_exact_roundtrip COMMAND alp_fusion_bench
        --data-dir "${CMAKE_CURRENT_SOURCE_DIR}/vendor/alp/data/generated" --validate-only)
    find_package(Python3 COMPONENTS Interpreter)
    if(Python3_FOUND)
        add_test(NAME python_analysis_tests COMMAND "${Python3_EXECUTABLE}" -m unittest discover
            -s "${CMAKE_CURRENT_SOURCE_DIR}/tests" -v)
        set_tests_properties(python_analysis_tests PROPERTIES
            WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
            ENVIRONMENT "ALP_TEST_BINARY=$<TARGET_FILE:alp_fusion_bench>")
    endif()
endif()
