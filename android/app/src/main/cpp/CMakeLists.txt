cmake_minimum_required(VERSION 3.22.1)
project(flashraw LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

set(LIBRAW_DIR "${CMAKE_CURRENT_SOURCE_DIR}/third_party/LibRaw")
if (NOT EXISTS "${LIBRAW_DIR}/CMakeLists.txt")
    message(FATAL_ERROR "缺少 LibRaw CMake 源码目录: ${LIBRAW_DIR}（请由 CI 或脚本预先下载 LibRaw-0.21.3 + LibRaw-cmake）")
endif()

# 关闭不需要的重型可选依赖，保留纯净 16-bit 线性解码与内嵌 JPEG 缩略图提取
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(ENABLE_OPENMP OFF CACHE BOOL "" FORCE)
set(ENABLE_LCMS OFF CACHE BOOL "" FORCE)
set(ENABLE_JASPER OFF CACHE BOOL "" FORCE)
set(ENABLE_RAWSPEED OFF CACHE BOOL "" FORCE)
set(ENABLE_EXAMPLES OFF CACHE BOOL "" FORCE)
set(ENABLE_DCRAW_DEBUG OFF CACHE BOOL "" FORCE)
set(ENABLE_TESTS OFF CACHE BOOL "" FORCE)
set(BUILD_TESTING OFF CACHE BOOL "" FORCE)

add_subdirectory("${LIBRAW_DIR}" "${CMAKE_CURRENT_BINARY_DIR}/libraw_build" EXCLUDE_FROM_ALL)

add_library(flashraw SHARED raw_bridge.cpp)

target_include_directories(flashraw PRIVATE
    "${LIBRAW_DIR}"
    "${LIBRAW_DIR}/libraw"
)

# 兼容 LibRaw-cmake 中静态库目标名 raw / raw_r
if (TARGET raw)
    set(LIBRAW_TARGET raw)
elseif (TARGET raw_r)
    set(LIBRAW_TARGET raw_r)
elseif (TARGET libraw::raw)
    set(LIBRAW_TARGET libraw::raw)
else()
    message(FATAL_ERROR "未找到 LibRaw 静态库目标 (raw / raw_r)")
endif()

find_library(LOG_LIB log)
find_library(Z_LIB z)

target_link_libraries(flashraw PRIVATE
    ${LIBRAW_TARGET}
    ${LOG_LIB}
    ${Z_LIB}
)
