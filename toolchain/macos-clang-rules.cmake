# Loaded via CMAKE_USER_MAKE_RULES_OVERRIDE, after the platform modules: on a
# Linux host (no sw_vers) Platform/Darwin.cmake leaves rpath support off, and
# without it CMake rejects every @rpath framework the Qt kit imports.
set(CMAKE_SHARED_LIBRARY_RUNTIME_C_FLAG "-Wl,-rpath,")
