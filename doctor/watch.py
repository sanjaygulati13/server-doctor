"""
The crash watcher (runs all the time as doctor-watch.service).

What it watches:
  - the whole journal (system services, user services and the kernel), read
    as JSON so every line carries its unit and time;
  - Docker containers that die with an error or are killed for memory;
  - each watched app's address, once a minute (doctor/health.py), for apps
    that still run but have stopped answering.

How it stays crash-safe:
  - Its place in the journal (the cursor) and in Docker's event stream is
    saved every few seconds. After a restart, or a reboot, it reads on from
    there, so crashes that happened while it was down (or that rebooted the
    machine) are still found.
  - A settled incident is written to data/queue/ before anything else
    happens. Each one is analysed in its own process (doctor.investigate), so
    a crash or hang there cannot take the watcher down; a queued incident
    survives restarts and is tried up to MAX_ATTEMPTS times.
  - It tells systemd it is alive (sd_notify WATCHDOG=1) only while its
    readers are running; if one dies or the loop hangs, systemd restarts it.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time

from doctor import config, health, notify, sources, store
from doctor.rca import KIND_WORDS
from doctor.log import log


MAX_ATTEMPTS = 3
INVESTIGATION_TIMEOUT_SECONDS = 3 * 3600
SAVE_POSITION_SECONDS = 5
# Don't replay more than this after a long outage: old crashes are history.
MAX_REPLAY_SECONDS = 2 * 86400
# Docker exit codes that mean "stopped on purpose" (0 = done, 143 = SIGTERM).
NORMAL_EXIT_CODES = {"0", "143"}


# ---------- telling systemd we are alive ----------

def sd_notify(message):
    """Send one message to systemd (Type=notify, WatchdogSec). No-op outside systemd."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return

    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(address)
            sock.sendall(message.encode())
        except OSError:
            pass


# ---------- reading the journal and Docker ----------

def journal_line(entry):
    """A journal JSON entry as one readable line: time, unit, message."""
    seconds = int(entry.get("__REALTIME_TIMESTAMP", "0")) / 1_000_000
    when = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(seconds))
    unit = entry.get("_SYSTEMD_USER_UNIT") or entry.get("_SYSTEMD_UNIT") or entry.get("SYSLOG_IDENTIFIER", "")
    if entry.get("_TRANSPORT") == "kernel":
        unit = "kernel"
    message = entry.get("MESSAGE", "")
    if isinstance(message, list):  # journald stores non-UTF-8 messages as bytes
        message = bytes(message).decode(errors="replace")
    return seconds, f"{when} {unit}: {message}"


def journal_command(cursor):
    command = ["journalctl", "--no-pager", "-o", "json", "-f"]
    if cursor:
        command += ["--after-cursor", cursor]
    else:
        command += ["-n", "0"]
    return command


def docker_event_line(event):
    """A Docker event as (time, line), or None when it is not a crash."""
    action = event.get("Action", "")
    attributes = event.get("Actor", {}).get("Attributes", {})
    name = attributes.get("name", "?")
    when = event.get("time", time.time())
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(when))

    if action == "oom":
        return when, f"{stamp} docker: container {name} was killed by the OOM killer"
    if action == "die" and attributes.get("exitCode", "0") not in NORMAL_EXIT_CODES:
        return when, f"{stamp} docker: container {name} died with exit code {attributes.get('exitCode')}"
    return None


# ---------- turning lines into incidents ----------

class Collector:
    """
    Groups the lines of each crash into one incident per service and queues
    it once it has settled. Several services can be open at once (one may be
    crash-looping while another crashes once).
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.open = {}
        self.last_report = store.read_state().get("last_report", {})

    def add(self, when, line, place_before=None):
        """place_before: where to replay from if this line opens an incident."""
        service = sources.service_of(line)
        if " docker: container " in line:
            service = "container:" + line.split(" docker: container ", 1)[1].split(" ", 1)[0]

        kind = sources.crash_kind(line)

        with self.lock:
            joined = False
            for incident in self.open.values():
                if when - incident["first_seen"] > config.INCIDENT_SETTLE_SECONDS:
                    continue
                # A line names its service, or (kernel GPU lines) none: then it
                # belongs to every crash open at that moment.
                if service is None or service == incident.get("service"):
                    incident["lines"].append(line)
                    if kind:
                        incident["kind"] = sources.stronger_kind(incident["kind"], kind)
                    joined = True
            if joined:
                return

            if not kind:
                return

            # The watcher does not report itself; systemd restarts it.
            if service and service.startswith("doctor"):
                return

            if not config.watches(service):
                return

            key = service or kind
            self.open[key] = {"kind": kind, "service": service, "first_seen": when, "lines": [line],
                              "place_before": place_before}
            threading.Timer(config.INCIDENT_SETTLE_SECONDS, self.settle, args=(key,)).start()

    def oldest_open_place(self):
        """The replay point of the oldest incident not yet queued, or None."""
        with self.lock:
            if not self.open:
                return None
            oldest = min(self.open.values(), key=lambda incident: incident["first_seen"])
            return oldest["place_before"] or {}

    def settle(self, key=None):
        with self.lock:
            keys = [key] if key else list(self.open)
            for name in keys:
                self.settle_now(name)

    def settle_now(self, key):
        """Queue one open incident (the caller holds self.lock)."""
        incident = self.open.pop(key, None)
        if incident is None:
            return

        incident.pop("place_before", None)
        report_key = f"{incident['kind']}:{incident.get('service')}"
        last = self.last_report.get(report_key)
        if last is not None and incident["first_seen"] - last < config.INCIDENT_COOLDOWN_SECONDS:
            log(f"skipping a repeat of {report_key} inside the cooldown")
            return
        self.last_report[report_key] = incident["first_seen"]
        store.write_state(last_report=self.last_report)

        incident_id = time.strftime("%Y%m%d-%H%M%S", time.localtime(incident["first_seen"]))
        incident_id += "-" + (incident.get("service") or incident["kind"]).replace(":", "-")
        incident["id"] = incident_id
        incident["attempts"] = 0
        write_queued(incident)

        what = incident.get("service") or "a process"
        when = time.strftime("%a %H:%M", time.localtime(incident["first_seen"]))
        title, priority = TITLES.get(incident["kind"], ("Crash", 4))
        notify.send(
            f"{title}: {what}",
            f"{what} {KIND_WORDS.get(incident['kind'], 'crashed')} at {when}. "
            "A root cause report follows when the GPU is free.",
            tags=["rotating_light"],
            priority=priority,
        )


# The first phone message per kind. An error the app survived is less urgent than a crash.
TITLES = {
    "hang": ("Not answering", 4),
    "error": ("Error", 3),
}


# ---------- the queue on disk ----------

def write_queued(incident):
    """Atomic write: a crash mid-write leaves the old file or none, never half a file."""
    final = store.path("queue", f"{incident['id']}.json")
    partial = final + ".partial"
    with open(partial, "w") as file:
        json.dump(incident, file, indent=2)
    os.replace(partial, final)


def queued_files():
    directory = store.path("queue", "x")
    directory = os.path.dirname(directory)
    return sorted(os.path.join(directory, name) for name in os.listdir(directory) if name.endswith(".json"))


def investigate_queue_forever():
    while True:
        for path in queued_files():
            investigate_one(path)
        time.sleep(15)


def investigate_one(path):
    with open(path) as file:
        incident = json.load(file)

    incident["attempts"] = incident.get("attempts", 0) + 1
    write_queued(incident)
    log(f"investigating {incident['id']} (attempt {incident['attempts']})")
    try:
        # The child must not talk to systemd's watchdog socket; only the watcher does.
        environment = {name: value for name, value in os.environ.items() if name != "NOTIFY_SOCKET"}
        result = subprocess.run(
            [sys.executable, "-m", "doctor.investigate", path],
            timeout=INVESTIGATION_TIMEOUT_SECONDS,
            env=environment,
        )
        succeeded = result.returncode == 0
    except subprocess.TimeoutExpired:
        succeeded = False

    if succeeded:
        os.replace(path, store.path("queue", "done", os.path.basename(path)))
        return

    if incident["attempts"] >= MAX_ATTEMPTS:
        os.replace(path, store.path("queue", "failed", os.path.basename(path)))
        notify.send("Crash report failed", f"doctor tried {MAX_ATTEMPTS} times to analyse {incident['id']} "
                    "and gave up. The logs are in its queue/failed folder.", tags=["warning"])


# ---------- the readers ----------

class Position:
    """Where we are in the journal and in Docker's events, saved every few seconds."""

    def __init__(self):
        state = store.read_state()
        self.cursor = state.get("journal_cursor")
        self.docker_since = state.get("docker_since")
        self.saved_at = 0
        if time.time() - state.get("position_saved_at", time.time()) > MAX_REPLAY_SECONDS:
            log("the saved position is too old; starting from now")
            self.cursor = None
            self.docker_since = None

    def save_soon(self, collector):
        """
        Save where to start reading after a restart. While a crash is still
        being collected, that is the place just before it: if the machine
        reboots now (a GPU watchdog may reboot it seconds after a driver
        fault), the replay reads the crash again.
        """
        if time.time() - self.saved_at < SAVE_POSITION_SECONDS:
            return

        self.saved_at = time.time()
        cursor = self.cursor
        docker_since = self.docker_since
        held = collector.oldest_open_place()
        if held is not None:
            cursor = held.get("cursor")
            docker_since = held.get("docker_since", docker_since)
        store.write_state(journal_cursor=cursor, docker_since=docker_since, position_saved_at=self.saved_at)


def read_journal(collector, position):
    while True:
        process = subprocess.Popen(journal_command(position.cursor), stdout=subprocess.PIPE, text=True)
        for raw in process.stdout:
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            when, line = journal_line(entry)
            collector.add(when, line, place_before={"cursor": position.cursor, "docker_since": position.docker_since})
            position.cursor = entry.get("__CURSOR", position.cursor)
            position.save_soon(collector)
        log("journalctl stopped; starting it again from the saved position")
        time.sleep(5)


def read_docker(collector, position):
    while True:
        since = str(int(position.docker_since or time.time()))
        command = ["docker", "events", "--since", since, "--format", "{{json .}}",
                   "--filter", "type=container", "--filter", "event=die", "--filter", "event=oom"]
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, stderr=subprocess.DEVNULL)
        except OSError:
            log("docker is not available; not watching containers")
            return
        for raw in process.stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            crash = docker_event_line(event)
            if crash:
                place = {"cursor": position.cursor, "docker_since": position.docker_since}
                collector.add(*crash, place_before=place)
            position.docker_since = event.get("time", position.docker_since)
            position.save_soon(collector)
        time.sleep(10)


# ---------- start-up ----------

def note_restart():
    """Warn once when the watcher itself keeps restarting."""
    state = store.read_state()
    starts = [moment for moment in state.get("watch_starts", []) if time.time() - moment < 900]
    starts.append(time.time())
    store.write_state(watch_starts=starts)
    if len(starts) == 3:
        notify.send("doctor keeps restarting", "The crash watcher restarted 3 times in 15 minutes. "
                    "Check: journalctl --user -u doctor-watch", tags=["warning"])


def clear_own_stale_lock_note():
    """If doctor died holding the GPU lock, the kernel freed the lock; clear our note too."""
    import fcntl

    try:
        with open(config.GPU_LOCK_FILE, "r+") as lock:
            note = json.loads(lock.read() or "{}")
            if note.get("app") != "doctor":
                return
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock.seek(0)
            lock.truncate()
            log("cleared doctor's own stale note from the GPU lock file")
    except (OSError, ValueError):
        pass


def main():
    note_restart()
    clear_own_stale_lock_note()
    collector = Collector()
    position = Position()

    readers = [
        threading.Thread(target=read_journal, args=(collector, position), daemon=True, name="journal"),
        threading.Thread(target=read_docker, args=(collector, position), daemon=True, name="docker"),
        threading.Thread(target=investigate_queue_forever, daemon=True, name="queue"),
        threading.Thread(target=health.HealthChecker(collector.add).run_forever, daemon=True, name="health"),
    ]
    for reader in readers:
        reader.start()

    sd_notify("READY=1")
    log("watching the journal, the kernel log and Docker for crashes, and the apps' health checks")
    while True:
        # Only say we are alive while the journal reader and the queue are running.
        if readers[0].is_alive() and readers[2].is_alive():
            sd_notify("WATCHDOG=1")
        else:
            log("a reader thread stopped; letting systemd restart the watcher")
        time.sleep(30)


if __name__ == "__main__":
    main()
