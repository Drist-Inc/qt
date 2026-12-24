include("${CMAKE_CURRENT_LIST_DIR}/windows-clang-cl.cmake")
list(APPEND CMAKE_TRY_COMPILE_PLATFORM_VARIABLES CMAKE_CLANG_VFS_OVERLAY)
# Match Qt's shared CRT ABI; the application and WebRTC keep their static CRT.
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreadedDLL")
