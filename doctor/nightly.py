"""
The nightly review (doctor-nightly.timer, 02:30). It runs only when the day
had activity: requests to the apps, warnings or crashes since the last run.

The local LLM reads what you asked the apps for, what failed, the warnings
and the week's earlier proposals, and looks for:
  - things you asked for more than once (a sign something is not working),
  - manual steps that should be automated,
  - problems building up (memory, failing jobs, repeated warnings).
It writes a short readable message for the phone; the full proposals are
kept for the Saturday roundup.
"""

import json
import subprocess
import sys
import time

from doctor import config, llm, notify, sources, store
from doctor.log import log

PROMPT = """You look after a home server that runs AI apps on a GPU, for one person. Each night
you read what that person asked the apps for today, what failed, and the server's warnings.

Look for, in this order:
1. Things they asked for more than once, today or in earlier nights' notes: a repeated request or
   a repeated failure usually means something is broken or missing.
2. Steps they or the apps do by hand that should be automatic.
3. Problems building up: memory or swap, the same warning again and again, jobs that fail.

Be concrete: name the app, the request or the log line. Do not invent problems; if the day was
fine, say so in one sentence. Do not repeat a proposal from earlier nights unless it happened
again (then say it is a repeat). Never suggest anything that deletes data.

Reply with one JSON object:
{
  "headline": "under 60 characters",
  "message": "the phone message: plain sentences, at most 8 short lines, most important first",
  "proposals": [
    {"title": "short", "why": "the evidence", "change": "what to change", "kind": "fix | automate | watch",
     "repeat": true or false, "urgency": "critical | normal | low"}
  ]
}"""


def had_activity(requests, warnings, incidents):
    return bool(requests or warnings or incidents)


def build_request(requests, warnings, incidents, earlier):
    names = ", ".join(app["name"] for app in config.APPS) or "(none set)"
    parts = [f"== The apps: {names} ==", "", "== What was asked of the apps today =="]
    if requests:
        for job in requests:
            error = f" ERROR: {job['error']}" if job["error"] else ""
            parts.append(f"{job['when']} {job['app']} {job['kind']} [{job['status']}]: {job['words']}{error}")
    else:
        parts.append("(nothing)")

    parts += ["", "== Server warnings today ==", sources.trim(warnings, 25_000) or "(none)"]
    parts += ["", "== Crash reports today =="]
    parts += [text for _, text in incidents] or ["(none)"]
    parts += ["", "== Memory now ==", sources.memory()]
    parts += ["", "== Earlier nights' notes (last 7 days) =="]
    parts += [f"--- {name}\n{text}" for name, text in earlier] or ["(none)"]
    lessons = store.lessons()
    if lessons:
        parts += ["", "== Lessons from crashes ==", lessons[-6000:]]
    return "\n".join(parts)


def check_the_watcher():
    """Someone has to watch the watcher: this timer runs even when it is down."""
    result = subprocess.run(["systemctl", "--user", "is-active", "doctor-watch"], capture_output=True, text=True)
    if result.stdout.strip() != "active":
        notify.send("doctor's crash watcher is down",
                    f"doctor-watch is {result.stdout.strip() or 'unknown'}. Crashes are not being reported. "
                    "Check: systemctl --user status doctor-watch", tags=["warning"], priority=4)


def run(force=False):
    check_the_watcher()
    state = store.read_state()
    since = state.get("nightly_last_run", time.time() - 86400)
    now = time.time()

    requests = sources.requests_since(since)
    warnings = sources.warnings(since, now)
    incidents = [entry for entry in store.recent("incidents", 1)]
    if not force and not had_activity(requests, warnings, incidents):
        log("no activity since the last run; nothing to review")
        store.write_state(nightly_last_run=now)
        return

    earlier = [(name, text) for name, text in store.recent("nightly", 7) if name.endswith(".md")]
    request = build_request(requests, warnings, incidents, earlier)
    with llm.session("nightly review", config.GPU_WAIT_NIGHTLY_SECONDS):
        reply = llm.ask(PROMPT, request)

    if not reply.get("message"):
        log("the LLM gave no usable answer")
        notify.send("Nightly review failed", "The local LLM gave no usable answer tonight.", tags=["warning"])
        return

    date = time.strftime("%Y-%m-%d")
    proposals = reply.get("proposals") or []
    lines = [f"# {date}: {reply.get('headline', '')}", "", reply["message"], "", "## Proposals"]
    for proposal in proposals:
        repeat = " (repeat)" if proposal.get("repeat") else ""
        lines.append(f"- **{proposal.get('title', '')}**{repeat} [{proposal.get('kind', '')}, "
                     f"{proposal.get('urgency', '')}]: {proposal.get('change', '')} Why: {proposal.get('why', '')}")
    store.write(f"nightly/{date}.md", "\n".join(lines) + "\n")
    store.write(f"nightly/{date}.json", json.dumps(reply, indent=2))

    critical = [proposal for proposal in proposals if proposal.get("urgency") == "critical"]
    priority = 4 if critical else 3
    notify.send(f"Nightly: {reply.get('headline', date)}", reply["message"], tags=["crescent_moon"], priority=priority)
    store.write_state(nightly_last_run=now)
    log(f"nightly review done: {len(proposals)} proposals")


if __name__ == "__main__":
    run(force="--force" in sys.argv)
