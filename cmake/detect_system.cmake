# Copyright (c) 2022, Eugene Gershnik
# SPDX-License-Identifier: BSD-3-Clause

include(CheckCXXSourceCompiles)
include(CheckIncludeFiles)
include(CheckLibraryExists)
include(CheckFunctionExists)
include(CheckStructHasMember)
include(CMakePushCheckState)

check_cxx_source_compiles("
    #include <linux/netlink.h>
    #include <linux/rtnetlink.h>
    int main() {}" 
HAVE_NETLINK)

if (NOT HAVE_NETLINK)

    check_cxx_source_compiles("
        #include <sys/socket.h>
        #include <sys/types.h>
        #include <net/if.h>
        #include <net/if_dl.h>
        #include <net/route.h>
        #include <sys/socket.h>
        int main() { 
            int x = PF_ROUTE;
            size_t s = sizeof(rt_msghdr);
        }" 
    HAVE_PF_ROUTE)

    check_cxx_source_compiles("
        #include <sys/socket.h>
        #include <sys/types.h>
        #include <net/if.h>
        #include <net/if_dl.h>
        #include <sys/socket.h>
        #include <sys/sysctl.h>
        int main() { 
            int x = NET_RT_IFLIST; 
        }" 
    HAVE_SYSCTL_PF_ROUTE)

    check_cxx_source_compiles("
        #include <sys/socket.h>
        #include <sys/sockio.h>
        #include <netinet/in.h>
        #include <net/if.h>
        int main() { 
            int x = SIOCGLIFCONF; 
            lifconf conf{};
        }" 
    HAVE_SIOCGLIFCONF)

    check_cxx_source_compiles("
        #include <sys/socket.h>
        #include <sys/sockio.h>
        #include <netinet/in.h>
        #include <net/if.h>
        int main() {
            int x = SIOCGIFCONF;
            ifconf conf{};
        }"
    HAVE_SIOCGIFCONF)

endif()

check_struct_has_member("struct sockaddr" "sa_len" "sys/types.h;sys/socket.h" HAVE_SOCKADDR_SA_LEN)
check_struct_has_member("struct tm" "tm_gmtoff" "time.h" HAVE_TM_TM_GMTOFF)


check_include_files(execinfo.h HAVE_EXECINFO_H)
check_library_exists(execinfo backtrace "" HAVE_EXECINFO_LIB)

check_cxx_source_compiles("
    #include <cxxabi.h>
    int main() { 
        int stat;
        abi::__cxa_demangle(\"abc\", 0, 0, &stat); 
    }"
HAVE_CXXABI_H)


check_cxx_source_compiles("
    #include <cxxabi.h>
    int main() { 
        using x = decltype(abi::__cxa_throw);
    }"
HAVE_ABI_CXA_THROW)

block()
    set(CMAKE_CXX_STANDARD 20)
    set(CMAKE_CXX_STANDARD_REQUIRED ON)
    check_cxx_source_compiles("
        #include <chrono>
        int main() {
            std::chrono::system_clock::time_point now;
            std::chrono::time_point<std::chrono::system_clock, std::chrono::days> days;
            std::chrono::year_month_day date{days};
            std::chrono::hh_mm_ss time{now - days};
        }" 
    HAVE_STD_CHRONO_YMD)
endblock()

# The following section looks up runtime paths at build time. 
# Depending on a setup this might or might not work for cross-compiling
# Thus the kill-switch WSDDN_NO_TARGET_PATHS_DETECTION. 
# If cross-compiling path detection cannot work set it to ON. This makes
# CMake invoker responsible for setting any desired flags detected below. 
if (NOT WSDDN_NO_TARGET_PATHS_DETECTION)

    if (NOT DEFINED USERADD_PATH)
        find_program(USERADD_PATH useradd PATHS /usr/sbin /bin NO_DEFAULT_PATH)
        if (USERADD_PATH)
            message(STATUS "Looking for useradd - found at ${USERADD_PATH}")
        else()
            message(STATUS "Looking for useradd - not found")
        endif()
    endif()

    if (NOT DEFINED GROUPADD_PATH)
        find_program(GROUPADD_PATH groupadd PATHS /usr/sbin /bin NO_DEFAULT_PATH)
        if (GROUPADD_PATH)
            message(STATUS "Looking for groupadd - found at ${GROUPADD_PATH}")
        else()
            message(STATUS "Looking for groupadd - not found")
        endif()
    endif()

    if (NOT DEFINED PW_PATH)
        find_program(PW_PATH pw PATHS /usr/sbin NO_DEFAULT_PATH)
        if (PW_PATH)
            message(STATUS "Looking for pw - found at ${PW_PATH}")
        else()
            message(STATUS "Looking for pw - not found")
        endif()
    endif()

    # Alpine Linux needs special treatment

    if (NOT DEFINED IS_ALPINE_LINUX)
        if(EXISTS "/etc/os-release")
            file(STRINGS "/etc/os-release" OS_RELEASE_CONTENTS)
            foreach(line IN LISTS OS_RELEASE_CONTENTS)
                if(line MATCHES "^ID=alpine$")
                    set(IS_ALPINE_LINUX TRUE CACHE INTERNAL "whether this is Alpine Linux")
                    message(STATUS "This is Alpine Linux")
                    break()
                endif()
            endforeach()
        endif()
        if (NOT DEFINED IS_ALPINE_LINUX)
            set(IS_ALPINE_LINUX FALSE CACHE INTERNAL "whether this is Alpine Linux")
        endif()
    endif()

    if(IS_ALPINE_LINUX)
        if (NOT DEFINED ADDUSER_PATH)
            find_program(ADDUSER_PATH adduser PATHS /usr/sbin NO_DEFAULT_PATH)
            if (ADDUSER_PATH)
                message(STATUS "Looking for adduser - found at ${ADDUSER_PATH}")
            else()
                message(STATUS "Looking for adduser - not found")
            endif()
        endif()

        if (NOT DEFINED ADDGROUP_PATH)
            find_program(ADDGROUP_PATH addgroup PATHS /usr/sbin NO_DEFAULT_PATH)
            if (ADDGROUP_PATH)
                message(STATUS "Looking for addgroup - found at ${ADDGROUP_PATH}")
            else()
                message(STATUS "Looking for addgroup - not found")
            endif()
        endif()

    endif()

endif()

find_program(ASCIIDOCTOR_PATH asciidoctor)
