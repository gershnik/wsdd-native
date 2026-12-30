// Copyright (c) 2022, Eugene Gershnik
// SPDX-License-Identifier: BSD-3-Clause

#ifndef HEADER_SYSTEMD_H_INCLUDED
#define HEADER_SYSTEMD_H_INCLUDED

#include "daemon.h"

#if CAN_HAVE_SYSTEMD

#define SD_EMERG   "<0>"  /* system is unusable */
#define SD_ALERT   "<1>"  /* action must be taken immediately */
#define SD_CRIT    "<2>"  /* critical conditions */
#define SD_ERR     "<3>"  /* error conditions */
#define SD_WARNING "<4>"  /* warning conditions */
#define SD_NOTICE  "<5>"  /* normal but significant condition */
#define SD_INFO    "<6>"  /* informational */
#define SD_DEBUG   "<7>"  /* debug-level messages */

namespace systemd {
    void notifyStatus(DaemonStatus status);
    bool stdoutIsJournal();
}

#endif

#endif
