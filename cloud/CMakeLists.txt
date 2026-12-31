cmake_minimum_required(VERSION 3.16)
project(rpc_cloud LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

find_package(Threads REQUIRED)

# Unzip the Discord Social SDK C++ archive here so that this path contains
# include/discordpp.h (and lib/release/libdiscord_partner_sdk.so on Linux).
set(DISCORD_SDK_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/lib/discord_social_sdk"
    CACHE PATH "Directory containing the Discord Social SDK (include/discordpp.h)")

find_path(DISCORD_SDK_INCLUDE_DIR
  NAMES discordpp.h
  PATHS "${DISCORD_SDK_ROOT}/include" "${DISCORD_SDK_ROOT}"
  NO_DEFAULT_PATH)
if(NOT DISCORD_SDK_INCLUDE_DIR)
  message(FATAL_ERROR
    "Discord Social SDK header (discordpp.h) not found under ${DISCORD_SDK_ROOT}.\n"
    "Download the C++ SDK from the Discord Developer Portal (your app -> Discord Social SDK -> Downloads)\n"
    "and unzip it so that cloud/lib/discord_social_sdk/include/discordpp.h exists.")
endif()

if(WIN32)
  set(_discord_sdk_names discord_partner_sdk discord_partner_sdk.lib)
elseif(APPLE)
  set(_discord_sdk_names discord_partner_sdk libdiscord_partner_sdk.dylib)
else()
  set(_discord_sdk_names discord_partner_sdk libdiscord_partner_sdk.so)
endif()

find_library(DISCORD_SDK_LIBRARY
  NAMES ${_discord_sdk_names}
  PATHS
    "${DISCORD_SDK_ROOT}/lib/release"
    "${DISCORD_SDK_ROOT}/lib"
    "${DISCORD_SDK_ROOT}/bin/release"
    "${DISCORD_SDK_ROOT}/bin"
    "${DISCORD_SDK_ROOT}"
  NO_DEFAULT_PATH)
if(NOT DISCORD_SDK_LIBRARY)
  message(FATAL_ERROR
    "Discord Social SDK library not found under ${DISCORD_SDK_ROOT}.\n"
    "Expected libdiscord_partner_sdk.so (Linux), libdiscord_partner_sdk.dylib (macOS), "
    "or discord_partner_sdk.lib/.dll (Windows) in the SDK archive.")
endif()

message(STATUS "Discord SDK headers: ${DISCORD_SDK_INCLUDE_DIR}")
message(STATUS "Discord SDK library: ${DISCORD_SDK_LIBRARY}")

add_executable(rpc-cloud src/main.cpp)
target_include_directories(rpc-cloud PRIVATE
  "${DISCORD_SDK_INCLUDE_DIR}"
  "${CMAKE_CURRENT_SOURCE_DIR}/third_party")
target_link_libraries(rpc-cloud PRIVATE "${DISCORD_SDK_LIBRARY}" Threads::Threads)

# Copy the SDK shared library next to the binary and use an executable-relative
# rpath, so the binary can be moved/started from any working directory.
if(APPLE)
  set(_rpath "@executable_path")
elseif(UNIX)
  set(_rpath "$ORIGIN")
endif()
if(UNIX)
  set_target_properties(rpc-cloud PROPERTIES
    BUILD_WITH_INSTALL_RPATH TRUE
    INSTALL_RPATH "${_rpath}")
endif()

add_custom_command(TARGET rpc-cloud POST_BUILD
  COMMAND ${CMAKE_COMMAND} -E copy_if_different
          "${DISCORD_SDK_LIBRARY}"
          "$<TARGET_FILE_DIR:rpc-cloud>"
  COMMENT "Copying Discord Social SDK shared library next to rpc-cloud")
