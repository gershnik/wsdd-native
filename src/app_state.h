// Copyright (c) 2022, Eugene Gershnik
// SPDX-License-Identifier: BSD-3-Clause

#ifndef HEADER_APP_STATE_H_INCLUDED
#define HEADER_APP_STATE_H_INCLUDED

#include "xml_wrapper.h"
#include "command_line.h"
#include "pid_file.h"
#include "config.h"
#include "daemon.h"
#include "logger.h"

class AppState {
public:
    AppState(int argc, char ** argv, std::set<int> untouchedSignals);
    
    void reload();
    
    auto config() const -> const refcnt_ptr<Config> {
        return m_config;
    }
    
    auto shouldFork() const -> bool {
        return m_currentCommandLine.chrootDir || m_currentCommandLine.runAs;
    }
    
    
    void preFork();
    
    void postForkInServerProcess() noexcept;

    void notify(DaemonStatus status);

private:
    void init();
    void refresh();
    void ensureNonRoot();

    class DaemonizeCompletion {
    public:
        DaemonizeCompletion(ptl::FileDescriptor && pipe):
            m_pipe(std::move(pipe))
        {}
        DaemonizeCompletion(const DaemonizeCompletion &) = delete;
        DaemonizeCompletion & operator=(const DaemonizeCompletion &) = delete;
        DaemonizeCompletion(DaemonizeCompletion &&) = default;
        DaemonizeCompletion & operator=(DaemonizeCompletion &&) = default;

        void complete();
    private:
        ptl::FileDescriptor m_pipe;
    };

    DaemonizeCompletion daemonize();

    void setLogLevel();
    void setLogOutput();
    void setPidFile();

    static void closeAllExcept(const int * first, const int * last);
private:
    std::set<int> m_untouchedSignals;
    CommandLine m_origCommandLine;
    CommandLine m_currentCommandLine;
    XmlParserInit m_xmlInit;
    bool m_consoleIsColor = false;
    
    bool m_isInitialized = false;
    PidFile m_pidFile;
    refcnt_ptr<Config> m_config;
    size_t m_fdLimit;
};

#endif
