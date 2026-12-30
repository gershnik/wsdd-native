// Copyright (c) 2022, Eugene Gershnik
// SPDX-License-Identifier: BSD-3-Clause

#include "app_state.h"
#include "sys_util.h"

// Basic initialization
// This is called from main and due to the chicken-and-the-egg problem
// any errors here will be reported to stderr. Keep it basic, exception
// free as much as possible and do just enough to make AppState functional 
// based on command line only. Defer everything possible to the init() call
AppState::AppState(int argc, char ** argv, std::set<int> untouchedSignals):
    m_untouchedSignals(std::move(untouchedSignals)){

    auto colorStatus = Argum::environmentColorStatus();

    m_origCommandLine.parse(argc, argv, colorStatus);
    m_currentCommandLine = m_origCommandLine;

    auto devNull = ptl::FileDescriptor::open("/dev/null", O_RDWR);
    redirectStdFile(stdin, devNull);
    if (m_currentCommandLine.daemon) {
        redirectStdFile(stdout, devNull);
        redirectStdFile(stderr, devNull);
    } else {
        m_consoleIsColor = Argum::shouldUseColor(colorStatus, stdout);
    }

    //set the log level and destination per command line so
    //everything that follows, including config file load, uses it
    //and not the defaults
    setLogLevel();
    setLogOutput();        
}

void AppState::reload() {
    if (!m_isInitialized)
        init();
    else
        refresh();
    
    m_config = Config::make(m_currentCommandLine, m_fdLimit - 20);
}

// The full initialization. Command-line log is already set up,
// errors will be reported to it and the app has been daemonized if
// needed. The main goal here is to load the config file, update
// things based on it and do any other deferrable initialization.
void AppState::init() {
    if (m_origCommandLine.configFile) {
        m_currentCommandLine.mergeConfigFile(*m_origCommandLine.configFile);
    
        if (m_currentCommandLine.logLevel != m_origCommandLine.logLevel)
            setLogLevel();

        if (m_currentCommandLine.logFile != m_origCommandLine.logFile
#if HAVE_OS_LOG
            || m_currentCommandLine.logToOsLog != m_origCommandLine.logToOsLog
#endif
        ) {
            setLogOutput();
        }
    }

    ensureNonRoot();

    std::optional<DaemonizeCompletion> daemonizeCompletion;
    if (m_currentCommandLine.daemon)
        daemonizeCompletion.emplace(daemonize());

    setPidFile();
    
    m_fdLimit = getSoftFdLimit();
    if (m_fdLimit < 1024)
        m_fdLimit = setSoftFdLimit(1024);
    // We need about 15 global sockets + (4 per address * # of addresses) + at least one
    // for an HTTP connection on each
    // server manager will adjust per address, we reserve only 20 globals here
    if (m_fdLimit < 26) {
        throw std::runtime_error(fmt::format("The number of file descriptors ({}) available to this process is too low", m_fdLimit));
    } 
    WSDLOG_DEBUG("File descriptor limit: {}", m_fdLimit);

    if (daemonizeCompletion)
        daemonizeCompletion->complete();

    m_isInitialized = true;
}

// Reloading of config file and updating things based on it
void AppState::refresh() {

    if (!m_origCommandLine.configFile)
        return;

    auto curLogLevel = m_currentCommandLine.logLevel;
    auto curLogFile = m_currentCommandLine.logFile;
#if HAVE_OS_LOG
    auto curOsLog = m_currentCommandLine.logToOsLog;
#endif
    auto curPidFile = m_currentCommandLine.pidFile;
    
    m_currentCommandLine = m_origCommandLine;
    m_currentCommandLine.mergeConfigFile(*m_origCommandLine.configFile);

    if (m_currentCommandLine.logLevel != curLogLevel)
        setLogLevel();

    if (m_currentCommandLine.logFile != curLogFile
#if HAVE_OS_LOG
        || m_currentCommandLine.logToOsLog != curOsLog
#endif
    ) {
        setLogOutput();
    }

    ensureNonRoot();

    if (m_currentCommandLine.pidFile != curPidFile)
        setPidFile();
}

void AppState::ensureNonRoot() {
    if (getuid() != 0) 
        return;
        
    if (!m_currentCommandLine.runAs) {
        WSDLOG_DEBUG("Running as root but no account to run under is specified in configuration. Using {}", WSDDN_DEFAULT_USER_NAME);
        auto pwd = ptl::Passwd::getByName(WSDDN_DEFAULT_USER_NAME);
        if (pwd) {
            m_currentCommandLine.runAs = Identity(pwd->pw_uid, pwd->pw_gid);
        } else  {
            WSDLOG_INFO("User {} does not exist, trying to create", WSDDN_DEFAULT_USER_NAME);
            m_currentCommandLine.runAs = Identity::createDaemonUser(WSDDN_DEFAULT_USER_NAME);
        
            if (!m_currentCommandLine.runAs) {
                WSDLOG_INFO("User creation is not supported on this platform");
                WSDLOG_CRITICAL("Running network service as a root is extremely insecure and is not allowed.\n"
                                "Please use one of the following approaches: \n"
                                "  * pass `--user username` command line option to specify which account to run network code under\n"
                                "  * start " WSDDN_PROGNAME " under a non-root account (if using systemd consider DynamicUser approach)"
                );
                m_pidFile = PidFile();
                exit(EXIT_FAILURE);
            }
        }
    }
    if (!m_currentCommandLine.chrootDir) {
        bool haveFailFs = failFsAvailable();
        if (haveFailFs) {
            WSDLOG_DEBUG("Running as root but no chroot specified in configuration. Using FailFS");
            m_currentCommandLine.chrootDir = "failfs:/";
        } else {
            WSDLOG_DEBUG("Running as root but no chroot specified in configuration. Using {}", WSDDN_DEFAULT_CHROOT_DIR);
            createMissingDirs(WSDDN_DEFAULT_CHROOT_DIR, S_IRUSR | S_IWUSR | S_IXUSR | S_IRGRP | S_IXGRP, Identity::admin());
            m_currentCommandLine.chrootDir = WSDDN_DEFAULT_CHROOT_DIR;
        }
    }
}

void AppState::preFork() {
    fflush(stdout);
    fflush(stderr);
}

void AppState::postForkInServerProcess() noexcept {
    loggerPostForkInServerProcess();
    m_pidFile = PidFile();
    
    if (m_currentCommandLine.chrootDir) {
        WSDLOG_DEBUG("Changing root directory");
        if (*m_currentCommandLine.chrootDir == "failfs:/") {
            enterFailFs();
        } else {
            ptl::changeRoot(*m_currentCommandLine.chrootDir);
            ptl::changeDirectory("/");
        }
    }
    if (m_currentCommandLine.runAs) {
        WSDLOG_DEBUG("Changing identity");
        m_currentCommandLine.runAs->setMyIdentity();
    }
}

void AppState::notify([[maybe_unused]] DaemonStatus status) {
#if CAN_HAVE_SYSTEMD
    systemd::notifyStatus(status);
#endif
}

void AppState::setLogLevel() {
    if (m_currentCommandLine.logLevel) {
        setMinLogSeverity(*m_currentCommandLine.logLevel);
    } else {
        setMinLogSeverity(LogSeverity::Info);
    }
}

void AppState::setLogOutput() {

#if HAVE_OS_LOG
    if (m_currentCommandLine.logToOsLog && *m_currentCommandLine.logToOsLog) {
        setLogToOsLog();
        return;
    }
#endif
    
    if (m_currentCommandLine.logFile) {
        setLogToFile(*m_currentCommandLine.logFile);
        return;
    }

#if CAN_HAVE_SYSTEMD
    if (systemd::stdoutIsJournal()) {
        setLogToSystemD();
        return;
    }
#endif
    
    setLogToConsole(m_consoleIsColor);
}

void AppState::setPidFile() {
    if (m_currentCommandLine.pidFile) {
        auto maybePidFile = PidFile::open(*m_currentCommandLine.pidFile);
        if (!maybePidFile)
            throw std::runtime_error("another copy of this application is already running");
        m_pidFile = std::move(*maybePidFile);
    } else {
        m_pidFile = PidFile();
    }
}


auto AppState::daemonize() -> DaemonizeCompletion {

    auto [reportPipeRead, reportPipeWrite] = ptl::Pipe::create();
    
    fflush(stdout);
    fflush(stderr);

    // 1. Close all open file descriptors except standard input, output, and error
    //    This is only meaningfull if you exec - we don't
    
    // 2. Reset all signal handlers to their default
    for(int sig = 1; sig < NSIG; ++sig) {
        if (!m_untouchedSignals.contains(sig))
            (void)signal(sig, SIG_DFL); 
    }

    // 3. Reset the signal mask
    auto allSigs = ptl::SignalSet::all();
    for(auto sig: m_untouchedSignals)
        allSigs.del(sig);
    std::error_code ec;
    ptl::setSignalProcessMask(SIG_UNBLOCK, allSigs.get());
    
    // 4. Sanitize the environment block. Eh...

    // 5. Call fork(), to create a background process.

    preFork();
    auto childProcess = ptl::forkProcess();

    if (childProcess) {
        reportPipeWrite.close();
        int ret = EXIT_FAILURE;

        char report;
        ssize_t res = readFile(reportPipeRead, &report, 1, ec);
        if (res == 1) {
            WSDLOG_INFO("Daemon successfully started");
            ret = EXIT_SUCCESS;
        } else {
            WSDLOG_INFO("Daemon failed to start");
        }

        // 15. Call exit() in the original process.
        exit(ret);
    }

    reportPipeRead.close();

    // 6. In the child, call setsid() to detach from any terminal and create an independent session.

    ptl::setSessionId();
    
    // 7. Call fork() again, to ensure that the daemon can never re-acquire a terminal again.

    preFork();
    childProcess = ptl::forkProcess();

    // 8. Call exit() in the first child, so that only the second child
    //    (the actual daemon process) stays around. This ensures that
    //    the daemon process is re-parented to init/PID 1, as all daemons should be.

    if (childProcess) 
        exit(EXIT_SUCCESS);
    
    // 8a. Start a new process group. This prevents the initial invoker from killing
    //     the daemon if it (or somebody) kills the process group 
    ptl::setProcessGroupId(0, 0);
    
    // 9. Connect /dev/null to standard input, output, and error. ... We are handling output outside of this
    // 10. Reset the umask to 0... We handle it differently

    // 11. Change the current directory to the root directory (/), in order to 
    //     avoid that the daemon involuntarily blocks mount points from being unmounted.

    ptl::changeDirectory("/");
    
    // 12. Write the daemon PID to a PID file... We handle it later
    // 13. Drop privileges, if possible and applicable... We handle it later

    return DaemonizeCompletion(std::move(reportPipeWrite));
}

void AppState::DaemonizeCompletion::complete() {
    // 14. From the daemon process, notify the original process started that initialization is complete.
    char c = 0;
    writeFile(m_pipe, &c, 1);
    m_pipe = ptl::FileDescriptor();
}
