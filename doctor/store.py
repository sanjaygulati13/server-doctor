"""
Doctor's own files, all under DATA_DIR:

  state.json            when each review last ran
  lessons.md            one line per root cause found: what not to do again
  incidents/<id>/       one folder per crash: logs.txt, rca.md, fix.md
  nightly/<date>.md     each night's proposals
  weekly/<year-week>.md each Saturday roundup
"""

import json
import os
import time

from doctor import config


def path(*parts):
    full = os.path.join(config.DATA_DIR, *parts)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    return full


def read_state():
    try:
        with open(path("state.json")) as file:
            return json.load(file)
    except (OSError, ValueError):
        return {}


def write_state(**changes):
    state = read_state()
    state.update(changes)
    with open(path("state.json"), "w") as file:
        json.dump(state, file, indent=2)


def write(relative, text):
    with open(path(relative), "w") as file:
        file.write(text)


def read(relative, default=""):
    try:
        with open(path(relative)) as file:
            return file.read()
    except OSError:
        return default


def lessons():
    return read("lessons.md")


def add_lesson(text):
    line = f"- {time.strftime('%Y-%m-%d')}: {text.strip()}\n"
    with open(path("lessons.md"), "a") as file:
        file.write(line)


def recent(folder, days):
    """Text of the files in a folder changed in the last N days, newest last."""
    directory = os.path.join(config.DATA_DIR, folder)
    if not os.path.isdir(directory):
        return []

    cutoff = time.time() - days * 86400
    found = []
    for name in sorted(os.listdir(directory)):
        full = os.path.join(directory, name)
        if os.path.isdir(full):
            full = os.path.join(full, "rca.md")
        if os.path.isfile(full) and os.path.getmtime(full) >= cutoff:
            with open(full) as file:
                found.append((name, file.read()))
    return found
