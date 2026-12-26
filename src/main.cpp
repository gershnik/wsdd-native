// Copyright (c) 2022, Eugene Gershnik
// SPDX-License-Identifier: BSD-3-Clause

#include "app_state.h"
#include "server_manager.h"
#include "exc_handling.h"

#define EXIT_RELOAD 2

static_assert(EXIT_RELOAD != EXIT_FAILURE);


static std::random_device g_RandomDevice;
std::mt19937 g_Random(g_RandomDevice());

static ptl::SignalSet g_controlSignals;

static void setDefaultSignalHandlers() {
    ptl::setSignalHandler(SIGINT, [](int) { _exit(EXIT_SUCCESS); });
    ptl::setSignalHandler(SIGTERM, [](int) { _exit(EXIT_SUCCESS); });
    ptl::setSignalHandler(SIGHUP, [](int) { });
}

static inline void blockSignals() {
    ptl::setSignalProcessMask(SIG_BLOCK, g_controlSignals);
}
static inline void unblockSignals() {
    ptl::setSignalProcessMask(SIG_UNBLOCK, g_controlSignals);
}

static auto waitForChild(ptl::ChildProcess & childProcess) -> std::pair<int, bool> {
    
    WSDLOG_INFO("Waiting for child");

    static std::atomic<sig_atomic_t> reload;
    static std::atomic<sig_atomic_t> term;
    static pid_t childPidForHandlers;
    
    reload = 0;
    term = 0;
    childPidForHandlers = childProcess.get();

    auto oldSigInt = ptl::setSignalHandler(SIGINT, [](int) {
        term = 1;
        (void)::kill(childPidForHandlers, SIGINT);
    });
    auto oldSigTerm = ptl::setSignalHandler(SIGTERM, [](int) {
        term = 1;
        (void)::kill(childPidForHandlers, SIGTERM);
    });
    auto oldSigHup = ptl::setSignalHandler(SIGHUP, [](int) {
        reload = 1;
        (void)::kill(childPidForHandlers, SIGINT);
    });
    
    unblockSignals();
    
    int status = 0;
    for ( ; ; ) {
        ptl::AllowedErrors<EINTR> ec;
        auto maybeStatus = childProcess.wait(ec);
        if (maybeStatus) {
            status = *maybeStatus;
            break;
        }
    }

    blockSignals();
    ptl::setSignalHandler(SIGINT, oldSigInt);
    ptl::setSignalHandler(SIGTERM, oldSigTerm);
    ptl::setSignalHandler(SIGHUP, oldSigHup);
    
    assert(!childProcess);
    
    if (WIFSIGNALED(status)) { //child exited by signal
        int termsig = WTERMSIG(status);
        if (termsig == SIGINT) {
            WSDLOG_INFO("Child killed by SIGINT");
            return {EXIT_SUCCESS, reload == 1 && term != 1};
        }
        WSDLOG_INFO("Child killed by signal {} - exiting", ptl::signalName(termsig));
        return {EXIT_FAILURE, false};
    }
    
    if (int exitCode = WEXITSTATUS(status); exitCode != 0)  { //child exited with failure
        if (exitCode == EXIT_RELOAD) {
            WSDLOG_INFO("Child exited with EXIT_RELOAD");
            return {EXIT_SUCCESS, term != 1};
        }
        WSDLOG_INFO("Child exited with code {} - exiting", exitCode);
        return {exitCode, false};
    }
    
    WSDLOG_INFO("Child exited successfully");
    return {EXIT_SUCCESS, reload == 1 && term != 1};
}


static bool serve(const refcnt_ptr<Config> & config, ptl::FileDescriptor * parentPipeDesc) {
    
    static char dummyBuffer[1];
    
    WSDLOG_INFO("Starting processing");
    
    asio::io_context ctxt;
    
    ServerManager serverManager(ctxt, config, createInterfaceMonitor, createHttpServer, createUdpServer);
    
    bool reload = false;
    std::optional<asio::readable_pipe> parentMonitorPipe;
    {
        asio::signal_set signals(ctxt, SIGINT, SIGTERM, SIGHUP);
        
        signals.async_wait([&](const asio::error_code & ec, int signo){
            if (ec)
                throw std::system_error(ec, "async waiting for signal failed");
            WSDLOG_INFO("Received signal: {}", ptl::signalName(signo));
            blockSignals();
            serverManager.stop(true);
            if (parentMonitorPipe)
                parentMonitorPipe.reset();
            if (signo == SIGHUP)
                reload = true;
        });
        unblockSignals();
        
        
        if (parentPipeDesc) {
            parentMonitorPipe.emplace(ctxt, parentPipeDesc->get());
            parentPipeDesc->detach();
            parentMonitorPipe->async_read_some(asio::buffer(dummyBuffer), [&](asio::error_code /*ec*/, size_t /*bytesRead*/) {
                if (!parentMonitorPipe) //if we are already stopped by a signal
                    return;
                WSDLOG_INFO("Parent process exited");
                kill(getpid(), SIGINT);
            });
        }
        
        serverManager.start();
        
        ctxt.run();

        if (reload) {
            //We need to re-check signals here in case TERM/INT got delivered 
            //while we were getting out of the Asio loop.
            
            //Loop while previous signals are available
            for ( ; ; ) {
                int pendingSignal = 0;
                signals.async_wait([&](const asio::error_code & ec, int signo){
                    if (!ec)
                        pendingSignal = signo;
                });
                ctxt.restart();
                ctxt.poll();
                if (pendingSignal == 0)
                    break;

                WSDLOG_INFO("Received signal: {}", ptl::signalName(pendingSignal));
                if (pendingSignal == SIGINT || pendingSignal == SIGTERM) {
                    reload = false;
                    break;
                }
            }
        }
    }
    
    //signals destructor resets to SIG_DFL
    setDefaultSignalHandlers();

    WSDLOG_INFO("Stopped processing");
    return reload;
}

static bool runStandalone(AppState & appState) {

    appState.notify(DaemonStatus::Ready);
    bool reload = serve(appState.config(), nullptr);
    
    if (!reload)
        appState.notify(DaemonStatus::Stopping);

    return reload;
}

static bool runChild(AppState & appState, ptl::Pipe & monitorPipe) {
#if HAVE_OS_LOG
    OsLogHandle::resetInChild();
#endif
    
    WSDLOG_INFO("Child started");
    
    appState.postForkInServerProcess();
    
    monitorPipe.writeEnd.close();
                    
    return serve(appState.config(), &monitorPipe.readEnd);
}

static auto runParent(AppState & appState,
                      ptl::ChildProcess & childProcess,
                      ptl::Pipe & monitorPipe) -> std::pair<int, bool> {
    monitorPipe.readEnd.close();
                
    appState.notify(DaemonStatus::Ready);
    auto [ret, reload] = waitForChild(childProcess);
    if (!reload) {
        appState.notify(DaemonStatus::Stopping);
    }
    return {ret, reload};
}

auto runServer(AppState & appState) -> int {
    
    try {
        auto fdLimit = appState.getFdLimit();
        if (fdLimit < 1024)
            fdLimit = appState.setFdLimit(1024);
        // We need about 15 global sockets + (4 per address * # of addresses) + at least one
        // for an HTTP connection on each
        // server manager will adjust per address, we reserve only 20 globals here
        if (fdLimit < 26) {
            WSDLOG_ERROR("The number of file descriptors ({}) available to this process is too low", fdLimit);
            return EXIT_FAILURE;
        }
        
        for ( ; ; ) {
            
            std::optional<ptl::ChildProcess> maybeChildProcess;
            //pipe must die before maybeChildProcess since
            //its destructor waits on child that exits when the
            //pipe is closed
            ptl::Pipe monitorPipe;
            
            appState.reload();
            
            g_httpMaxConnections = fdLimit - 20;
            
            if (appState.shouldFork()) {
                
                WSDLOG_INFO("Starting child");
                
                monitorPipe = ptl::Pipe::create();
                
                appState.preFork();
                
                maybeChildProcess = ptl::forkProcess();
            }
            
            if (!maybeChildProcess) { //standalone
                
                bool reload = runStandalone(appState);
                if (!reload)
                    return EXIT_SUCCESS;
                
            } else if (!*maybeChildProcess) { //child

                bool reload = runChild(appState, monitorPipe);
                
                return reload ? EXIT_RELOAD : EXIT_SUCCESS;
                
            } else { //parent

                auto [ret, reload] = runParent(appState, *maybeChildProcess, monitorPipe);
                if (!reload)
                    return ret;
            }
            
            appState.notify(DaemonStatus::Reloading);
            WSDLOG_INFO("Reloading configuration");
        }
        
    } catch (std::exception & ex) {
        WSDLOG_ERROR("Exception: {}", ex.what());
        WSDLOG_ERROR("{}", formatCaughtExceptionBacktrace());
    }
    return EXIT_FAILURE;
}

int main(int argc, char * argv[]) {
    
    try {
        g_controlSignals.add(SIGINT);
        g_controlSignals.add(SIGTERM);
        g_controlSignals.add(SIGHUP);
        blockSignals();
        
        setDefaultSignalHandlers();
        //avoid inherited SIGCHLD disposition
        ptl::setSignalHandler(SIGCHLD, SIG_DFL);
                
        umask(S_IRWXG | S_IRWXO);
        
        AppState appState(argc, argv, {SIGINT, SIGTERM, SIGHUP});
        
        return runServer(appState);
        
    } catch (std::exception & ex) {
        fmt::print(stderr, "Exception: {}\n", ex.what());
        fmt::print(stderr, "{}", formatCaughtExceptionBacktrace());
    }
    return EXIT_FAILURE;
}
