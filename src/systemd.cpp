#include "systemd.h"
#include "daemon.h"

#if CAN_HAVE_SYSTEMD

class SystemD {
public:
    SystemD():
        m_stdoutIsJournal(checkStdoutIsJournal()) {

        if (auto val = getenv("NOTIFY_SOCKET"))
            m_socketPath = val;
    }

    bool runningUnder() const
        { return !m_socketPath.empty(); }

    bool stdoutIsJournal() const
        { return m_stdoutIsJournal; }

    bool notify(std::string_view message, std::error_code & ec) const {
        /* If the variable is not set, the protocol is a noop */
        if (m_socketPath.empty()) {
            return true; /* Not set? Nothing to do */
        }

        sockaddr_un addr{ .sun_family = AF_UNIX, .sun_path = {} };

        /* Verify the argument first */
        if (!message.data()) {
            ec = std::error_code(EINVAL, std::system_category());
            return false;
        }

        if (message.empty()) {
            ec = std::error_code(EINVAL, std::system_category());
            return false;
        }
        

        /* Only AF_UNIX is supported, with path or abstract sockets */
        if (m_socketPath[0] != '/' && m_socketPath[0] != '@') {
            ec = std::error_code(EAFNOSUPPORT, std::system_category());
            return false;
        }

        /* Ensure there is room for NUL byte */
        if (m_socketPath.size() >= sizeof(addr.sun_path)) {
            ec = std::error_code(E2BIG, std::system_category());
            return false;
        }

        memcpy(addr.sun_path, m_socketPath.data(), m_socketPath.size());

        /* Support for abstract socket */
        if (addr.sun_path[0] == '@')
            addr.sun_path[0] = 0;

        auto fd = ptl::createSocket(AF_UNIX, SOCK_DGRAM|SOCK_CLOEXEC, 0, ec);
        if (!fd)
            return false;

        if (connect(fd.get(), (sockaddr *)&addr, offsetof(struct sockaddr_un, sun_path) + m_socketPath.size()) != 0) {
            ec = std::error_code(errno, std::system_category());
            return false;
        }

        auto written = writeFile(fd, message.data(), message.size(), ec);
        if (written < 0)
            return false;
        if (written != (ssize_t) message.size()) {
            ec = std::error_code(EPROTO, std::system_category());
            return false;
        }

        return true; /* Notified! */
    }

    static bool checkStdoutIsJournal() {
        const char * env = getenv("JOURNAL_STREAM");
        if (!env)
            return false;
        unsigned long long dev, ino;
        if (sscanf(env, "%llu:%llu", &dev, &ino) != 2)
            return false;
        struct stat st;
        if (fstat(STDOUT_FILENO, &st) != 0)
            return false;
        return st.st_dev == dev && st.st_ino == ino;
    }

private:
    std::string m_socketPath;
    bool m_stdoutIsJournal;
};

static SystemD g_systemD;

namespace systemd {
    void notifyStatus(DaemonStatus status) {
        if (!g_systemD.runningUnder())
            return;
        

        std::string env;
        switch(status) {
            case DaemonStatus::Ready: env += "READY=1"; break;
            case DaemonStatus::Reloading: {
                env += "RELOADING=1";
                struct timespec ts;
                clock_gettime(CLOCK_MONOTONIC, &ts);
                uint64_t usec = (uint64_t)ts.tv_sec * 1000000 + ts.tv_nsec / 1000;
                env += "\nMONOTONIC_USEC=";
                env += std::to_string(usec);
                break;
            }
            case DaemonStatus::Stopping: env += "STOPPING=1"; break;
        }
        env += "\nMAINPID=";
        env += std::to_string(getpid());
        std::error_code ec;
        g_systemD.notify(env, ec);
    }

    bool stdoutIsJournal() {
        return g_systemD.stdoutIsJournal();
    }
}

#endif
