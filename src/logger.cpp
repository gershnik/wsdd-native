// Copyright (c) 2022, Eugene Gershnik
// SPDX-License-Identifier: BSD-3-Clause

#include "logger.h"
#include "sys_util.h"
#include "util.h"

using namespace std::chrono;
using namespace std::literals;

std::atomic<LogSeverity> g_minLogSeverity{LogSeverity::Info};
isptr::internal::simple_lock LogMutex::s_logLock;
std::array<char, 4096> FmtSucksBufferBase::s_dest;
static std::pair<system_clock::time_point, std::string> g_lastFormattedTime = {{}, "1970-01-01 00-00-00"s};

static ptl::FileDescriptor g_savedStdOut;
static ptl::FileDescriptor g_savedStdErr;
static std::filesystem::path g_logFileName;
ptl::FileDescriptor g_logFile;
LogDestination g_logDest = LogDestination::Console;
bool g_logColorize = false;

void loggerPostForkInServerProcess() {
    g_savedStdOut.close();
    g_savedStdErr.close();
}

void formatLogTime(system_clock::time_point now, FmtSucksBuffer & buffer) {
    microseconds remainder;
    if (auto wholeSeconds = floor<seconds>(now); wholeSeconds != g_lastFormattedTime.first) {
    #if HAVE_STD_CHRONO_YMD
        auto wholeDays = floor<days>(now);
        year_month_day date{wholeDays};
        hh_mm_ss time{now - wholeDays};
        g_lastFormattedTime.first = wholeSeconds;
        g_lastFormattedTime.second.clear();
        fmt::format_to(std::back_inserter(g_lastFormattedTime.second),
                       "[{}-{:02}-{:02} {:02}:{:02}:{:02}", 
                       int(date.year()), unsigned(date.month()), unsigned(date.day()),
                       time.hours().count(), time.minutes().count(), time.seconds().count());
        remainder = duration_cast<microseconds>(time.subseconds());
    #else
        auto wholeTimeT = system_clock::to_time_t(wholeSeconds);
        struct tm temp;
        gmtime_r(&wholeTimeT, &temp);
        g_lastFormattedTime.first = wholeSeconds;
        g_lastFormattedTime.second.clear();
        fmt::format_to(std::back_inserter(g_lastFormattedTime.second),
                       "[{}-{:02}-{:02} {:02}:{:02}:{:02}", 
                       temp.tm_year + 1900, temp.tm_mon + 1, temp.tm_mday,
                       temp.tm_hour, temp.tm_min, temp.tm_sec);
        remainder = duration_cast<microseconds>(now - wholeSeconds);
    #endif
    } else {
        remainder = duration_cast<microseconds>(now - wholeSeconds);
    }
    buffer.append(g_lastFormattedTime.second.data(), 
                  g_lastFormattedTime.second.data() + g_lastFormattedTime.second.size());
    buffer.push_back('.');
    fmt::format_to(fmt::appender(buffer), "{:06}Z]", remainder.count());
}

void setLogToFile(const std::filesystem::path & filename) {
    std::lock_guard lock(g_logMutex);

    if (g_logDest == LogDestination::File) {
        if (g_logFileName == filename)
            return;
    } else {
        if (!g_savedStdOut)
            g_savedStdOut = ptl::duplicate(stdout);
        if (!g_savedStdErr)
            g_savedStdErr = ptl::duplicate(stderr);
    }

    g_logFileName = filename;

    std::optional<Identity> owner;
    mode_t mode = S_IRUSR | S_IWUSR;
    mode_t dirMode = mode | S_IXUSR;
    if (getuid() == 0) {
        //make root own it and let "standard" permissions apply
        owner = Identity::admin();
        mode |= S_IRGRP;
        dirMode |= S_IRGRP | S_IXGRP;
    }
    
    createMissingDirs(filename.parent_path(), dirMode, owner);

    g_logFile = ptl::FileDescriptor::open(filename, O_WRONLY | O_CREAT | O_APPEND, mode);
    if (owner) {
        auto admin = Identity::admin();
        ptl::changeOwner(g_logFile, admin.uid(), admin.gid());
        ptl::changeMode(g_logFile, S_IRUSR | S_IWUSR | S_IRGRP);
    }
    
    g_logDest = LogDestination::File;
    g_logColorize = false;

    redirectStdFile(stdout, g_logFile);
    redirectStdFile(stderr, g_logFile);
}

void setLogToConsole(bool colorize) {
    std::lock_guard lock(g_logMutex);

    if (g_logDest == LogDestination::File) {
        redirectStdFile(stdout, g_savedStdOut);
        redirectStdFile(stderr, g_savedStdErr);
    }
    g_logDest = LogDestination::Console;
    g_logColorize = colorize;
}

#if CAN_HAVE_SYSTEMD
void setLogToSystemD() {
    std::lock_guard lock(g_logMutex);

    if (g_logDest == LogDestination::File) {
        redirectStdFile(stdout, g_savedStdOut);
        redirectStdFile(stderr, g_savedStdErr);
    }
    g_logDest = LogDestination::SystemD;
    g_logColorize = false;
}
#endif

#if HAVE_OS_LOG
void setLogToOsLog() {
    std::lock_guard lock(g_logMutex);

    if (g_logDest == LogDestination::File) {
        redirectStdFile(stdout, g_savedStdOut);
        redirectStdFile(stderr, g_savedStdErr);
    }
    g_logDest = LogDestination::OsLog;
    g_logColorize = false;
}
#endif

void FmtSucksBuffer::grow(fmt::detail::buffer<char> & sup, size_t /*capacity*/) {
    auto & self = static_cast<FmtSucksBuffer &>(sup);
    self.flush();
}

void FmtSucksBuffer::flush() {
    std::error_code ec;
    const char * str = data();
    size_t size = this->size();
    struct cleanup { FmtSucksBuffer * self; ~cleanup() { self->clear(); } } cleanup{this};
    auto remaining = size;
    while(remaining) {
        ptl::io_ssize_t written;
        for (;;) {
            written = ptl::writeFile(m_fd, str, remaining, ec);
            if (!ec)
                break;
            if (ec != std::errc::interrupted)
                return;
        }
        str += written;
        remaining -= written;
    }
}

#if CAN_HAVE_SYSTEMD

void FmtSucksBufferSystemD::grow(fmt::detail::buffer<char> & sup, size_t /*capacity*/) {
    auto & self = static_cast<FmtSucksBufferSystemD &>(sup);
    self.flush(false);
}

void FmtSucksBufferSystemD::flush(bool final) {
    auto writePartial = [](std::span<const char> src) {
        std::error_code ec;
        while(src.size()) {
            ptl::io_ssize_t written;
            for (;;) {
                written = ptl::writeFile(STDOUT_FILENO, src.data(), src.size(), ec);
                if (!ec)
                    break;
                if (ec != std::errc::interrupted)
                    return;
            }
            src = src.subspan(written);
        }
    };

    //NOTE: this algorithm assumes that the very first line of the log 
    //      input is severity-prefixed by caller
    std::span<char> src(data(), size());
    while (!src.empty()) {
        auto eol = std::find(src.begin(), src.end(), '\n');
        if (eol == src.end() || (final && eol == src.end() - 1)) {
            writePartial(src);
            break;
        }
        size_t prefixSize = eol - src.begin() + 1;
        writePartial(src.first(prefixSize));
        writePartial(systemdNameOf(m_sev));
        src = src.subspan(prefixSize);
    }
    clear();
}
#endif

#if HAVE_OS_LOG

void FmtSucksBufferOsLog::grow(fmt::detail::buffer<char> & sup, size_t /*capacity*/) {
    auto & self = static_cast<FmtSucksBufferOsLog &>(sup);
    self.flush();
}

void FmtSucksBufferOsLog::flush() {
    os_log_type_t type;
    switch(m_sev) {
        case LogSeverity::Critical:   type = OS_LOG_TYPE_FAULT;     break;
        case LogSeverity::Error:      type = OS_LOG_TYPE_ERROR;     break;
        case LogSeverity::Warning:    type = OS_LOG_TYPE_DEFAULT;   break;
        case LogSeverity::Info:       type = OS_LOG_TYPE_INFO;      break;
        default:                      type = OS_LOG_TYPE_DEBUG;     break;
    }

    s_dest[size()] = '\0';
    emit_os_log(OsLogHandle::get(), type, data());
    clear();
}

#endif