"""
The health check (a thread inside doctor-watch).

A crash shows up in the logs. An app that is still running but has stopped
answering does not: systemd sees a live process and does nothing. So every
minute doctor calls the address of each watched app in HEALTH_CHECKS. After
HEALTH_FAILURES misses in a row it hands the watcher one "stopped answering"
line, and from there it is handled like any other crash: one incident, a
phone message, a root cause report.

It never restarts the app. When the app answers again, it says so on the phone.
"""

import subprocess
import time
import urllib.error
import urllib.request

from doctor import config, notify
from doctor.log import log


def unit_is_active(service):
    """True when systemd says the service is running (user or system unit)."""
    for scope in (["--user"], []):
        command = ["systemctl", *scope, "is-active", f"{service}.service"]
        try:
            state = subprocess.run(command, capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            continue
        if state == "active":
            return True
    return False


def problem_with(url):
    """None when the app answered, otherwise a short reason."""
    try:
        with urllib.request.urlopen(url, timeout=config.HEALTH_TIMEOUT_SECONDS) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        status = error.code
    except (OSError, ValueError) as error:
        # Connection refused, a timeout or a bad address (URLError is an OSError).
        reason = getattr(error, "reason", error)
        return str(reason)[:200]

    # Any answer below 500 (even a 404) means the app's server is alive.
    if status >= 500:
        return f"HTTP {status}"
    return None


class HealthChecker:
    def __init__(self, add_line, now=time.time):
        """add_line(when, line) is the watcher's Collector.add."""
        self.add_line = add_line
        self.now = now
        self.misses = {}
        self.reported = set()

    def check_once(self):
        for service, url in config.HEALTH_CHECKS.items():
            if not config.watches(service):
                continue

            # Stopped on purpose, starting up, or crashed: the journal covers those.
            if not unit_is_active(service):
                self.misses.pop(service, None)
                continue

            problem = problem_with(url)
            if problem is None:
                self.answered(service)
            else:
                self.missed(service, url, problem)

    def answered(self, service):
        self.misses.pop(service, None)
        if service in self.reported:
            self.reported.discard(service)
            log(f"health: {service} answers again")
            notify.send(f"Answering again: {service}", f"{service} answers its health check again.",
                        tags=["white_check_mark"])

    def missed(self, service, url, problem):
        count = self.misses.get(service, 0) + 1
        self.misses[service] = count
        if count < config.HEALTH_FAILURES or service in self.reported:
            return

        self.reported.add(service)
        minutes = round(count * config.HEALTH_INTERVAL_SECONDS / 60)
        when = self.now()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(when))
        line = (f"{stamp} doctor-health: {service}.service stopped answering {url} "
                f"for {minutes} minutes (last error: {problem})")
        # Worded so the journal copy of this log line does not look like a crash line.
        log(f"health: {service} has not answered {count} checks in a row ({problem})")
        self.add_line(when, line)

    def run_forever(self):
        while True:
            try:
                self.check_once()
            except Exception as error:  # a bug here must not stop the crash watcher
                log(f"health: the check failed: {error}")
            time.sleep(config.HEALTH_INTERVAL_SECONDS)
