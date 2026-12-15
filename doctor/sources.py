"""
What doctor reads: the system and user journals, the apps' job files (what
you asked them for, and what failed), and the machine's memory at the time.
"""

import glob
import json
import os
import re
import subprocess
import time

from doctor import config

# Lines that mean something crashed or went wrong. Checked by the watcher as they arrive.
# Only services on the watch list open an incident, so a failing backup job elsewhere
# on the machine does not.
CRASH_PATTERNS = [
    ("oom", re.compile(r"killed by the OOM killer|Out of memory: Killed process|oom-kill:")),
    ("gpu", re.compile(r"device wedged|GPU reset|ring \S+ timeout|MES\(\d\) failed")),
    # A plain exit with an error code (for example an uncaught exception at start-up).
    ("exit", re.compile(r"Failed with result 'exit-code'")),
    ("failed", re.compile(r"Failed with result '(?!exit-code)")),
    ("container", re.compile(r"docker: container \S+ died with exit code")),
    # Written by doctor's own health check (doctor/health.py) when a running app stops answering.
    ("hang", re.compile(r"doctor-health: \S+\.service stopped answering")),
    # A Python error the app logged but survived (a failed request or job).
    ("error", re.compile(r"Traceback \(most recent call last\)")),
]

# When one incident collects lines of several kinds, it is reported as the strongest.
# A traceback followed by "Failed with result 'exit-code'" is a crash, not just an error.
KIND_STRENGTH = ["error", "hang", "exit", "failed", "container", "oom", "gpu"]


def stronger_kind(first, second):
    if KIND_STRENGTH.index(second) > KIND_STRENGTH.index(first):
        return second
    return first

# Warnings worth a look in the nightly review, even if nothing crashed.
WARNING_PATTERN = re.compile(
    r"Traceback|Error|error:|failed|Failed|killed|Killed|timeout|Timeout|out of memory|swap",
)


def journal(since, until=None, kernel=False, unit=None, limit=4000, system=False):
    """
    Journal lines (short-iso format) since a unix time, newest last. The user
    journal by default; system=True reads the system one (system services).
    """
    command = ["journalctl", "--no-pager", "-o", "short-iso", "-n", str(limit),
               "--since", f"@{int(since)}"]
    if until:
        command += ["--until", f"@{int(until)}"]
    if kernel:
        command.append("-k")
    elif not system:
        command.append("--user")
    # unit: one unit name or a list of them (journalctl ORs repeated -u).
    units = [unit] if isinstance(unit, str) else (unit or [])
    for name in units:
        command += ["-u", name]

    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return []

    return [line for line in result.stdout.splitlines() if not line.startswith("-- ")]


def crash_kind(line):
    for kind, pattern in CRASH_PATTERNS:
        if pattern.search(line):
            return kind
    return None


def service_of(line):
    """The systemd unit a journal line is about, if it names one."""
    # A kernel OOM line names the whole cgroup path; the app is its last .service.
    match = re.search(r"task_memcg=\S*/([\w.-]+)\.service", line)
    if match:
        return match.group(1)

    # "user@1000.service" is the user's service manager, not an app.
    for name in re.findall(r"([\w@.-]+)\.service", line):
        if not name.startswith("user@"):
            return name
    return None


def warnings(since, until=None):
    """Interesting user-journal lines, without the noise of health checks."""
    lines = []
    units = watched_units()
    # An empty list (only containers or "kernel" watched) must not mean "every unit".
    user_lines = journal(since, until, unit=units) if units != [] else []
    for line in user_lines:
        if "GET /api/" in line or "HTTP/1.1\" 200" in line:
            continue
        if WARNING_PATTERN.search(line):
            lines.append(line)
    for line in journal(since, until, kernel=True):
        if not config.watches(service_of(line)):
            continue
        if crash_kind(line) or "oom" in line.lower():
            lines.append(line)
    return lines


def watched_units():
    """The systemd units on the watch list, or None when doctor watches everything."""
    if "*" in config.WATCHED:
        return None
    names = [name for name in config.WATCHED if name != "kernel" and not name.startswith("container:")]
    return [f"{name}.service" for name in sorted(names)]


def memory():
    """RAM, swap and the biggest processes, as a short text."""
    parts = []
    for command in (["free", "-h"], ["ps", "-eo", "rss,comm,args", "--sort=-rss"]):
        try:
            output = subprocess.run(command, capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        lines = output.splitlines()[:12]
        parts.append("\n".join(line[:160] for line in lines))
    return "\n\n".join(parts)


def requests_since(since):
    """
    What was asked of each app since a unix time: one dict per job with the
    app, when, the words typed, the status and any error.
    """
    found = []
    for app in config.APPS:
        for path in glob.glob(app["jobs"]):
            try:
                changed = os.path.getmtime(path)
                if changed < since:
                    continue
                with open(path) as file:
                    job = json.load(file)
            except (OSError, ValueError):
                continue

            words = " / ".join(str(job[key])[:300] for key in app["words"] if job.get(key))
            found.append({
                "app": app["name"],
                "when": time.strftime("%a %H:%M", time.localtime(job.get("created") or changed)),
                "kind": job.get("kind", ""),
                "words": words,
                "status": job.get("status", ""),
                "error": (job.get("error") or "")[:300],
            })
    found.sort(key=lambda job: job["when"])
    return found


def docker_logs(name, since, until):
    """The container's own log lines around a crash."""
    command = ["docker", "logs", "--timestamps", "--since", str(int(since)), "--until", str(int(until)), name]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return (result.stdout + result.stderr).splitlines()


def service_folder(service):
    """The working directory systemd runs a service in (user or system), or None."""
    for scope in (["--user"], []):
        command = ["systemctl", *scope, "show", f"{service}.service", "-p", "WorkingDirectory", "--value"]
        try:
            folder = subprocess.run(command, capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            continue
        folder = folder.lstrip("!-")
        if folder and os.path.isdir(folder) and folder != os.path.expanduser("~"):
            return folder
    return None


def service_docs(service):
    """
    What the model should know about the crashed service: its ARCHITECTURE.md,
    or else the start of its README, from the folder systemd runs it in.
    Returns (name, text) or None.
    """
    folder = service_folder(service)
    if not folder:
        return None

    # A helper unit may run in a subfolder of its app (my-app/worker),
    # so look a couple of folders up too, but never above the home folder.
    folders = [folder]
    home = os.path.expanduser("~")
    while len(folders) < 3:
        parent = os.path.dirname(folders[-1])
        if parent == folders[-1] or not parent.startswith(home + "/"):
            break
        folders.append(parent)

    for name, limit in (("ARCHITECTURE.md", 60_000), ("README.md", 15_000)):
        for place in folders:
            path = os.path.join(place, name)
            if os.path.isfile(path):
                with open(path) as file:
                    return path, file.read()[:limit]
    return None


def app_for_service(service):
    for app in config.APPS:
        if app.get("service") == service:
            return app
    return None


def trim(lines, limit=None):
    """Keep the newest lines that fit in the character budget."""
    limit = limit or config.MAX_LOG_CHARACTERS
    kept = []
    size = 0
    for line in reversed(lines):
        size += len(line) + 1
        if size > limit:
            kept.append("…(older lines cut)")
            break
        kept.append(line)
    return "\n".join(reversed(kept))
