"""
The Saturday roundup (doctor-weekly.timer, Saturday 09:00): the week's
nightly proposals, crash reports and drafted fixes, merged into one list to
go through together. It is written to weekly/<year>-W<week>.md and a short
version goes to the phone.
"""

import os
import subprocess
import sys
import time

from doctor import config, llm, notify, store
from doctor.log import log

PROMPT = """You prepare the weekly review of a home server's notes for its owner. You get the past
week's nightly proposals, crash reports and the fixes drafted on git branches.

Merge duplicates, drop what was already fixed or turned out to be nothing, and rank the rest:
crashes and repeated problems first. For each item say in one line what to do.

Reply with one JSON object:
{
  "message": "the phone message: at most 10 short lines, a numbered list, most important first",
  "items": [{"title": "short", "do": "what to do", "evidence": "where it came from", "branch": "doctor/... or empty"}]
}"""


def fix_branches():
    """Branches doctor drafted, per app repository."""
    found = []
    for app in config.APPS:
        if not os.path.exists(os.path.join(app["repo"], ".git")):
            continue
        result = subprocess.run(["git", "-C", app["repo"], "branch", "--list", "doctor/*"],
                                capture_output=True, text=True)
        found += [f"{app['name']}: {name.strip()}" for name in result.stdout.splitlines()]
    return found


def run(force=False):
    nights = store.recent("nightly", 7)
    nights = [(name, text) for name, text in nights if name.endswith(".md")]
    incidents = store.recent("incidents", 7)
    branches = fix_branches()
    if not force and not (nights or incidents):
        log("a quiet week; no roundup")
        return

    parts = ["== Nightly notes =="]
    parts += [f"--- {name}\n{text}" for name, text in nights] or ["(none)"]
    parts += ["", "== Crash reports =="]
    parts += [f"--- {name}\n{text}" for name, text in incidents] or ["(none)"]
    parts += ["", "== Fix branches waiting =="]
    parts += branches or ["(none)"]

    with llm.session("weekly roundup", config.GPU_WAIT_NIGHTLY_SECONDS):
        reply = llm.ask(PROMPT, "\n".join(parts))

    if not reply.get("message"):
        notify.send("Weekly roundup failed", "The local LLM gave no usable answer.", tags=["warning"])
        return

    week = time.strftime("%G-W%V")
    lines = [f"# Week {week}", "", reply["message"], "", "## Items"]
    for item in reply.get("items") or []:
        branch = f" (branch `{item['branch']}`)" if item.get("branch") else ""
        lines.append(f"- **{item.get('title', '')}**{branch}: {item.get('do', '')} — {item.get('evidence', '')}")
    store.write(f"weekly/{week}.md", "\n".join(lines) + "\n")
    notify.send(f"Weekly roundup {week}", reply["message"] + f"\n\nFull list: doctor/data/weekly/{week}.md",
                tags=["clipboard"])
    log(f"weekly roundup {week} sent")


if __name__ == "__main__":
    run(force="--force" in sys.argv)
