// Copyright (c) 2022, Eugene Gershnik
// SPDX-License-Identifier: BSD-3-Clause

#ifndef HEADER_LOGGER_H_INCLUDED
#define HEADER_LOGGER_H_INCLUDED

#include "systemd.h"

enum class LogSeverity {
    Trace,
    Debug,
    Info,
    Warning,
    Error,
    Critical
};

constexpr inline char shortNameOf(LogSeverity sev) {
    switch(sev) {
        case LogSeverity::Trace: return 'T';
        case LogSeverity::Debug: return 'D';
        case LogSeverity::Info: return 'I';
        case LogSeverity::Warning: return 'W';
        case LogSeverity::Error: return 'E';
        case LogSeverity::Critical: return 'C';
    }
    std::terminate();
}

constexpr inline std::string_view nameOf(LogSeverity sev) {
    switch(sev) {
        case LogSeverity::Trace: return "trace";
        case LogSeverity::Debug: return "debug";
        case LogSeverity::Info: return "info";
        case LogSeverity::Warning: return "warning";
        case LogSeverity::Error: return "error";
        case LogSeverity::Critical: return "critical";
    }
    std::terminate();
}

#if CAN_HAVE_SYSTEMD

constexpr inline std::string_view systemdNameOf(LogSeverity sev) {
    switch(sev) {
        case LogSeverity::Trace:      
        case LogSeverity::Debug:      return SD_DEBUG;
        case LogSeverity::Info:       return SD_INFO;
        case LogSeverity::Critical:   return SD_CRIT;
        case LogSeverity::Warning:    return SD_WARNING;
        case LogSeverity::Error:      return SD_ERR;
    }
    std::terminate();
}

#endif

[[gnu::always_inline]]
inline
bool shouldLog(LogSeverity severity) { 
    extern std::atomic<LogSeverity> g_minLogSeverity;
    return severity >= g_minLogSeverity.load(std::memory_order_acquire); 
}

inline void setMinLogSeverity(LogSeverity severity) {
    extern std::atomic<LogSeverity> g_minLogSeverity;
    g_minLogSeverity.store(severity, std::memory_order_release); 
}

void doLog(LogSeverity severity, std::string_view str);

struct LogMutex {
    static void lock() noexcept
        { s_logLock.lock_read(); }
    static void unlock() noexcept
        { s_logLock.unlock(); }
private:
    static isptr::internal::simple_lock s_logLock;
};
static inline LogMutex g_logMutex{};

class FmtSucksBufferBase : public fmt::detail::buffer<char> {
protected:
    using base = fmt::detail::buffer<char>;
protected:
    FmtSucksBufferBase(void (*grow)(buffer& buf, size_t capacity), size_t size = s_dest.size()):
        base(grow, s_dest.data(), size_t(0), size)
    {}
    FmtSucksBufferBase(const FmtSucksBufferBase &) = delete;
    FmtSucksBufferBase &operator=(const FmtSucksBufferBase &) = delete;
    
protected:
    static std::array<char, 4096> s_dest;
};

class FmtSucksBuffer final : public FmtSucksBufferBase {
public:
    FmtSucksBuffer(int fd):
        FmtSucksBufferBase(grow),
        m_fd(fd) 
    {}
    
    void flush();
    
private:
    static void grow(base & sup, size_t capacity);
private:
    int m_fd;
};

#if CAN_HAVE_SYSTEMD
class FmtSucksBufferSystemD final : public FmtSucksBufferBase {
public:
    FmtSucksBufferSystemD(LogSeverity sev):
        FmtSucksBufferBase(grow),
        m_sev(sev) 
    {}
    
    void flush(bool final);
    
private:
    static void grow(base & sup, size_t capacity);
private:
    LogSeverity m_sev;
};
#endif

#if HAVE_OS_LOG
class FmtSucksBufferOsLog final : public FmtSucksBufferBase {
public:
    FmtSucksBufferOsLog(LogSeverity sev):
        FmtSucksBufferBase(grow, 1018), //1024 - 6* num of args
        m_sev(sev) 
    {}
    
    void flush();
    
private:
    static void grow(base & sup, size_t capacity);
private:
    LogSeverity m_sev;
};
#endif

enum class LogDestination {
    Console,
    File,
#if CAN_HAVE_SYSTEMD
    SystemD,
#endif
#if HAVE_OS_LOG
    OsLog
#endif
};

void setLogToFile(const std::filesystem::path & filename);
void setLogToConsole(bool colorize);
#if CAN_HAVE_SYSTEMD
    void setLogToSystemD();
#endif
#if HAVE_OS_LOG
    void setLogToOsLog();
#endif

void loggerPostForkInServerProcess();

template<class... Args>
inline
void logToFile(LogSeverity severity, fmt::format_string<Args...> str, Args &&... args) {
    extern ptl::FileDescriptor g_logFile;
    extern void formatLogTime(std::chrono::system_clock::time_point, FmtSucksBuffer &);

    auto now = std::chrono::system_clock::now();
    FmtSucksBuffer fmtSucks(g_logFile.get());
    formatLogTime(now, fmtSucks);
    fmt::format_to(fmt::appender(fmtSucks), " [{}] {} -- ", getpid(), shortNameOf(severity));
    fmt::format_to(fmt::appender(fmtSucks), str, std::forward<Args>(args)...);
    fmtSucks.push_back('\n');
    fmtSucks.flush();
}

template<class... Args>
inline
void logToConsole(LogSeverity severity, fmt::format_string<Args...> str, Args &&... args) {
    extern bool g_logColorize;
    
    FmtSucksBuffer fmtSucks(STDOUT_FILENO);
    std::string_view colorBegin, colorEnd;
    if (g_logColorize) {
        switch(severity) {
            break; case LogSeverity::Trace:
                colorBegin = Argum::makeColor<Argum::Color::faint>();
            break; case LogSeverity::Debug:
                colorBegin = Argum::makeColor<Argum::Color::cyan>();
            break; case LogSeverity::Info:
                //nothing
            break; case LogSeverity::Warning:
                colorBegin = Argum::makeColor<Argum::Color::bold, Argum::Color::yellow>();
            break; case LogSeverity::Error:
                colorBegin = Argum::makeColor<Argum::Color::bold, Argum::Color::red>();
            break; case LogSeverity::Critical:
                colorBegin = Argum::makeColor<Argum::Color::bold, Argum::Color::bright_white, Argum::Color::bg_red>();
        }
        if (!colorBegin.empty())
            colorEnd = Argum::makeColor<Argum::Color::normal>();
    }
    fmtSucks.append(colorBegin.data(), colorBegin.data() + colorBegin.size());
    fmt::format_to(fmt::appender(fmtSucks), "[{}] ", nameOf(severity));
    fmt::format_to(fmt::appender(fmtSucks), str, std::forward<Args>(args)...);
    fmtSucks.append(colorEnd.data(), colorEnd.data() + colorEnd.size());
    fmtSucks.push_back('\n');
    fmtSucks.flush();
}

#if CAN_HAVE_SYSTEMD
template<class... Args>
inline
void logToSystemD(LogSeverity severity, fmt::format_string<Args...> str, Args &&... args) {
    FmtSucksBufferSystemD fmtSucks(severity);
    auto sev = systemdNameOf(severity);
    fmtSucks.append(sev.data(), sev.data() + sev.size());
    fmt::format_to(fmt::appender(fmtSucks), str, std::forward<Args>(args)...);
    fmtSucks.push_back('\n');
    fmtSucks.flush(true);
}
#endif

#if HAVE_OS_LOG
template<class... Args>
inline
void logToOsLog(LogSeverity severity, fmt::format_string<Args...> str, Args &&... args) {
    FmtSucksBufferOsLog fmtSucks(severity);
    fmt::format_to(fmt::appender(fmtSucks), str, std::forward<Args>(args)...);
    if (fmtSucks.size())
        fmtSucks.flush();
}
#endif

template<class... Args>
inline
void log(LogSeverity severity, fmt::format_string<Args...> str, Args &&... args) {
    extern LogDestination g_logDest;

    if (!shouldLog(severity))
        return;

    std::lock_guard lock(g_logMutex);

    switch (g_logDest) {
    break; case LogDestination::File: 
        logToFile(severity, str, std::forward<Args>(args)...);
#if CAN_HAVE_SYSTEMD
    break; case LogDestination::SystemD: 
        logToSystemD(severity, str, std::forward<Args>(args)...);
#endif
#if HAVE_OS_LOG
    break; case LogDestination::OsLog: 
        logToOsLog(severity, str, std::forward<Args>(args)...);
#endif
    break; default: 
        logToConsole(severity, str, std::forward<Args>(args)...);
    }
}


#define WSDLOG_TRACE(str, ...)    do { if (shouldLog(LogSeverity::Trace))    log(LogSeverity::Trace, str __VA_OPT__(,) __VA_ARGS__);    } while(false)
#define WSDLOG_DEBUG(str, ...)    do { if (shouldLog(LogSeverity::Debug))    log(LogSeverity::Debug, str __VA_OPT__(,) __VA_ARGS__);    } while(false)
#define WSDLOG_INFO(str, ...)     do { if (shouldLog(LogSeverity::Info))     log(LogSeverity::Info, str __VA_OPT__(,) __VA_ARGS__);     } while(false)
#define WSDLOG_WARN(str, ...)     do { if (shouldLog(LogSeverity::Warning))  log(LogSeverity::Warning, str __VA_OPT__(,) __VA_ARGS__);  } while(false)
#define WSDLOG_ERROR(str, ...)    do { if (shouldLog(LogSeverity::Error))    log(LogSeverity::Error, str __VA_OPT__(,) __VA_ARGS__);    } while(false)
#define WSDLOG_CRITICAL(str, ...) do { if (shouldLog(LogSeverity::Critical)) log(LogSeverity::Critical, str __VA_OPT__(,) __VA_ARGS__); } while(false)

#endif
