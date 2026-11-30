# Native part of the Android app: the project's C code (src/) plus libusb,
# built from source (run android/fetch-deps.sh first).
cmake_minimum_required(VERSION 3.22)
project(sp1xx C)

get_filename_component(ROOT ${CMAKE_CURRENT_SOURCE_DIR}/../../../../.. ABSOLUTE)
# Record source paths relative to the project (assert messages, debug
# info), not the build machine's directories.
add_compile_options(-ffile-prefix-map=${ROOT}/= -ffile-prefix-map=${CMAKE_ANDROID_NDK}=ndk)
set(SRC ${ROOT}/src)
set(LIBUSB ${ROOT}/android/third_party/libusb-1.0.30)

if(NOT EXISTS ${LIBUSB}/libusb/core.c)
  message(FATAL_ERROR "libusb sources missing: run android/fetch-deps.sh")
endif()

# libusb, as in its android/jni/libusb.mk
add_library(usb-1.0 STATIC
  ${LIBUSB}/libusb/core.c
  ${LIBUSB}/libusb/descriptor.c
  ${LIBUSB}/libusb/hotplug.c
  ${LIBUSB}/libusb/io.c
  ${LIBUSB}/libusb/sync.c
  ${LIBUSB}/libusb/strerror.c
  ${LIBUSB}/libusb/os/linux_usbfs.c
  ${LIBUSB}/libusb/os/events_posix.c
  ${LIBUSB}/libusb/os/threads_posix.c
  ${LIBUSB}/libusb/os/linux_netlink.c)
target_include_directories(usb-1.0
  PRIVATE ${LIBUSB}/android ${LIBUSB}/libusb/os
  PUBLIC ${LIBUSB}/libusb)
target_compile_options(usb-1.0 PRIVATE -fvisibility=hidden -pthread -w)
target_link_libraries(usb-1.0 PUBLIC log)

# jbigkit: the printer's JBIG compression
set(JBIG ${ROOT}/android/third_party/jbigkit-2.1/libjbig)
add_library(jbig STATIC ${JBIG}/jbig.c ${JBIG}/jbig_ar.c)
target_include_directories(jbig PUBLIC ${JBIG})
target_compile_options(jbig PRIVATE -w)

# The app's library: status, settings and reports through the same command
# code as the ricoh-sp1xx tool (src/tool.c built as a library), and the
# print pipeline (render, scanned text, halftone, JBIG stream, spool).
add_library(sp1xx SHARED
  sp1xx_jni.c
  print_jni.c
  scan_jni.c
  ${SRC}/ddst.c
  ${SRC}/halftone.c
  ${SRC}/render.c
  ${SRC}/scantext.c
  ${SRC}/spool.c
  ${SRC}/pjlstream.c
  ${SRC}/ricohusb.c
  ${SRC}/proto.c
  ${SRC}/status.c
  ${SRC}/settings.c
  ${SRC}/json.c
  ${SRC}/tool.c)
target_include_directories(sp1xx PRIVATE ${SRC})
target_compile_definitions(sp1xx PRIVATE RICOH_TOOL_LIBRARY)
target_compile_options(sp1xx PRIVATE -std=c11 -Wall -Wextra
                       -Wno-deprecated-declarations)
target_link_libraries(sp1xx usb-1.0 jbig jnigraphics log m)
