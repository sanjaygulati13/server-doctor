"""
Settings, read from the environment (systemd loads .env). .env.example lists
them all; every value has a default.
"""

import json
import os

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _text(name, default):
    return os.environ.get(name, default)


def _number(name, default):
    return float(os.environ.get(name, default))


DATA_DIR = _text("DOCTOR_DATA_DIR", os.path.join(HERE, "data"))

# The local LLM (llama-swap, OpenAI-compatible).
LLM_URL = _text("LLM_URL", "http://127.0.0.1:8080/v1/chat/completions")
LLM_MODEL = _text("LLM_MODEL", "qwen3.8-27b-q5")
# Root causes need reasoning more than speed: the thinking variant of the same model.
LLM_RCA_MODEL = _text("LLM_RCA_MODEL", "qwen3.8-27b-q5-think")
LLM_STATUS_URL = _text("LLM_STATUS_URL", "http://127.0.0.1:8080/running")
LLM_MODEL_UNLOAD_URL = _text("LLM_MODEL_UNLOAD_URL", "http://127.0.0.1:8080/api/models/unload")
LLM_TIMEOUT_SECONDS = _number("LLM_TIMEOUT_SECONDS", 20 * 60)

# The GPU lock (a flock file) your GPU apps share. The LLM runs on the GPU, so
# doctor holds the lock for as long as it uses the model.
GPU_LOCK_FILE = os.path.expanduser(_text("GPU_LOCK_FILE", "~/.cache/gpu.lock"))
GPU_WAIT_NIGHTLY_SECONDS = _number("GPU_WAIT_NIGHTLY_SECONDS", 3 * 3600)
GPU_WAIT_INCIDENT_SECONDS = _number("GPU_WAIT_INCIDENT_SECONDS", 2 * 3600)

# Phone messages.
NTFY_URL = _text("NTFY_URL", "")
NTFY_TOKEN = _text("NTFY_TOKEN", "")

# After the first sign of a crash, keep collecting for this long, so one crash
# (OOM kill, restart, failed jobs) becomes one incident.
INCIDENT_SETTLE_SECONDS = _number("INCIDENT_SETTLE_SECONDS", 90)
# The same kind of crash of the same service gets one report per this long.
INCIDENT_COOLDOWN_SECONDS = _number("INCIDENT_COOLDOWN_SECONDS", 86400)

# The apps whose requests the nightly review reads, and where a fix can be
# drafted. A JSON list; see .env.example. Empty by default: doctor still
# watches and explains crashes, it just has no repository to draft fixes in.
APPS = json.loads(_text("DOCTOR_APPS", "") or "[]")
for _app in APPS:
    _app["repo"] = os.path.expanduser(_app.get("repo", ""))
    _app["jobs"] = os.path.expanduser(_app.get("jobs", ""))

# Running an app's tests on a drafted fix runs code the model wrote, with your
# user's rights. Off unless you set DOCTOR_RUN_TESTS=1.
RUN_TESTS = _text("DOCTOR_RUN_TESTS", "0") == "1"

# Which services doctor watches, as a comma list:
#   my-app                  a systemd unit (user or system), without ".service"
#   container:my-db         a Docker container
#   kernel                  crashes the kernel reports without naming a service (GPU resets)
#   *                       everything on the machine
# Show or change it with:  python3 -m doctor.services [add|remove] <name>
WATCH = _text("DOCTOR_WATCH", "kernel")
WATCHED = {name.strip() for name in WATCH.split(",") if name.strip()}


def watches(service):
    """True when doctor should report crashes of this service (None: a kernel line)."""
    if "*" in WATCHED:
        return True
    if service is None:
        return "kernel" in WATCHED
    return service in WATCHED


# Health checks: an address per watched service, called every minute. A service
# that is running but misses HEALTH_FAILURES calls in a row is reported as hung.
# Any answer below HTTP 500 counts as alive. A JSON object; see .env.example.
HEALTH_CHECKS = json.loads(_text("DOCTOR_HEALTH", "") or "{}")
HEALTH_INTERVAL_SECONDS = _number("HEALTH_INTERVAL_SECONDS", 60)
HEALTH_TIMEOUT_SECONDS = _number("HEALTH_TIMEOUT_SECONDS", 20)
# 5 misses a minute apart: a slow moment during a big GPU job is not a hang.
HEALTH_FAILURES = int(_number("HEALTH_FAILURES", 5))

# Your notes on the machine (hardware, services, GPU users, memory budget,
# earlier crashes), given to the model with every crash. Start from
# MACHINE.example.md; MACHINE.md itself is kept out of git.
MACHINE_DOC = os.path.expanduser(_text("MACHINE_DOC", os.path.join(HERE, "MACHINE.md")))

# How much log text one prompt may carry (the model's context is large, but
# a shorter prompt is faster and keeps the model on the point).
MAX_LOG_CHARACTERS = int(_number("MAX_LOG_CHARACTERS", 60_000))
