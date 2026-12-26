// Copyright (c) 2022, Eugene Gershnik
// SPDX-License-Identifier: BSD-3-Clause

#include "app_state.h"
#include "sys_util.h"

AppState::AppState(int argc, char ** argv, std::set<int> untouchedSignals):
    m_untouchedSignals(std::move(untouchedSignals)),
    m_envColorStatus(Argum::environmentColorStatus()),
    m_mainPid(getpid()),
    m_fdLimit(getSoftFdLimit()) {
        
    m_origCommandLine.parse(argc, argv, m_envColorStatus);
    m_currentCommandLine = m_origCommandLine;
}

void AppState::reload() {
    if (m_origCommandLine.configFile) {
        
        m_currentCommandLine = m_origCommandLine;
        m_currentCommandLine.mergeConfigFile(*m_origCommandLine.configFile);
        if (!m_isInitialized)
            init();
        else
            refresh();
        
    } else if (!m_isInitialized) {

        m_currentCommandLine = m_origCommandLine;
        init();
    }
    
    m_config = Config::make(m_currentCommandLine);
}

void AppState::init() {

    setLogLevel();

    auto devNull = ptl::FileDescriptor::open("/dev/null", O_RDWR);
    redirectStdFile(stdin, devNull);

    if (m_currentCommandLine.daemon) {
        redirectStdFile(stdout, devNull);
        redirectStdFile(stderr, devNull);
        setLogOutput();
        devNull.close();
        daemonize();
    } else {

        setLogOutput();
    }

    setPidFile();
    
    ensureNonRoot();

    m_mainPid = getpid();
    m_isInitialized = true;
}

void AppState::refresh() {

    ensureNonRoot();
    
    if (m_currentCommandLine.logLevel != m_logLevel)
        setLogLevel();
    
    setLogOutput();

    if ( m_currentCommandLine.pidFile != m_pidFilePath)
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
    m_logLevel = m_currentCommandLine.logLevel;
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
    
    setLogToConsole(Argum::shouldUseColor(m_envColorStatus, stdout));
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
    m_pidFilePath = m_currentCommandLine.pidFile;
}


void AppState::daemonize() {

    auto [reportPipeRead, reportPipeWrite] = ptl::Pipe::create();
    char reportBuf[1];
    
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

        ssize_t res = readFile(reportPipeRead, reportBuf, 1, ec);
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

    // 14. From the daemon process, notify the original process started that initialization is complete.

    reportBuf[0] = 0;
    writeFile(reportPipeWrite, reportBuf, 1);
}
