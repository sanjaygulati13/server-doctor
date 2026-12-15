"""
A crash, start to end: gather the logs, ask the local LLM for the root cause,
and, when the cause is in one of our own apps, draft a fix on a git branch
and run that app's tests on it.

A drafted fix is never merged, pushed or deployed. It waits on its branch
(doctor/<incident id>) for you to look at.
"""

import json
import os
import shlex
import subprocess
import time

from doctor import config, llm, notify, sources, store
from doctor.log import log

KIND_WORDS = {
    "oom": "ran out of memory and was killed",
    "gpu": "hit a GPU driver fault",
    "failed": "stopped with an error",
    "exit": "exited with an error code",
    "container": "(a Docker container) died with an error",
    "hang": "is still running but stopped answering its health check",
    "error": "logged a Python error but kept running",
}

RCA_PROMPT = """You are the reliability engineer for a home server that runs AI apps on a GPU.
The machine notes below describe its hardware, its services and how they share the GPU. Something
just went wrong with one service; the "Crash kind" line says what: a crash, a hang (the process still runs
but stopped answering requests), or an error the service logged and survived. For a hang, look
for what it was doing when its log went quiet (a stuck request, a lock, a long GPU job).

Find the ROOT CAUSE from the evidence: not "the process was killed" but why it needed what it
needed, and what change would stop it happening again. Quote the log lines that prove it. If the
evidence is not enough, say what is missing and keep confidence low. Use the lessons from earlier
crashes; if this is a repeat, say so. Check the recent commits: if one already fixes this cause
(the crash happened before it), say which one and set fix_is_in_app_code to false. A fix must not
make normal work impossible: compare any threshold you propose with the memory the machine has.

Reply with one JSON object:
{
  "title": "short name of the problem, under 60 characters",
  "what_happened": "2-3 plain sentences a non-expert can follow",
  "root_cause": "the underlying cause, 1-3 sentences",
  "evidence": ["log line or fact", "..."],
  "confidence": "high | medium | low",
  "repeat_of_lesson": "the earlier lesson this repeats, or empty",
  "lesson": "one sentence: what never to do again, specific enough to act on",
  "already_fixed_by": "the commit that already fixes it, or empty",
  "fix_idea": "the smallest change that removes the cause",
  "fix_is_in_app_code": true or false,
  "files_to_change": ["paths relative to the app's repository, at most 3"],
  "suspect_files": ["the app files whose code was running when it crashed, from the log lines; at most 3"]
}"""

CODE_PROMPT = """You are continuing a root cause analysis. Your first answer was made from the logs
alone. Now you also get the code of the files that were running at the crash. Read the code path
that the last log lines come from, and find the exact lines that caused it (for example: what
allocates the memory, and why that much). Correct your first answer where the code shows it was
wrong or vague. The fix must change those lines' behaviour, not only add a check around them.

Reply with the same JSON object as before, with every field filled in again."""

FIX_PROMPT = """You write the smallest safe code change for a known root cause. You get the root
cause, the fix idea and the full text of the files. Change only what the fix needs, keep the
existing style (clear names, one statement per line, comments that say why).

Each edit replaces one exact piece of text that appears exactly once in its file. Copy the "find"
text character for character from the file, with enough lines around it to be unique.

Reply with one JSON object:
{
  "edits": [{"file": "path as given", "find": "exact existing text", "replace": "new text"}],
  "explanation": "2-3 sentences: what the change does and why it fixes the cause",
  "risk": "what could go wrong with this change"
}"""


# The repository files listed for the model.
CODE_FILE_ENDINGS = (".py", ".sh", ".service", ".html", ".js", ".mjs", ".ts")


def git(repo, *args, check=True):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=check, timeout=120)


def evidence_for(incident):
    """The text the LLM gets: the crash lines, the service log, the kernel log, memory and jobs."""
    start = incident["first_seen"] - 15 * 60
    # Stop shortly after the crash: later lines (a restart, a re-run) are not evidence of the cause.
    end = incident["first_seen"] + 10 * 60
    service = incident.get("service")
    parts = [
        f"Crash kind: {incident['kind']} ({KIND_WORDS.get(incident['kind'], '')})",
        f"Service: {service or 'unknown'}",
        f"First seen: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(incident['first_seen']))}",
        "",
        "== The lines that triggered this report ==",
        "\n".join(incident["lines"][:60]),
    ]

    if service and service.startswith("container:"):
        name = service.split(":", 1)[1]
        parts += ["", f"== Docker logs of {name}, 15 minutes before the crash ==",
                  sources.trim(sources.docker_logs(name, start, end), 30_000)]
    elif service:
        unit = f"{service}.service"
        service_log = sources.journal(start, end, unit=unit) or sources.journal(start, end, unit=unit, system=True)
        service_log = [line for line in service_log if "GET /api/" not in line]
        parts += ["", f"== {service} log, 15 minutes before to now ==", sources.trim(service_log, 30_000)]

    kernel = [line for line in sources.journal(start, end, kernel=True) if "amdgpu" in line or "oom" in line.lower()
              or "Killed process" in line or "Out of memory" in line]
    parts += ["", "== Kernel (GPU and memory) ==", sources.trim(kernel, 12_000)]
    parts += ["", "== Memory now ==", sources.memory()]

    if os.path.isfile(config.MACHINE_DOC):
        with open(config.MACHINE_DOC) as file:
            parts += ["", "== The machine notes: hardware, services, GPU users, earlier crashes ==", file.read()]

    docs = sources.service_docs(service) if service and not service.startswith("container:") else None
    if docs:
        parts += ["", f"== How {service} is built ({docs[0]}) ==", docs[1]]

    app = sources.app_for_service(service) if service else None
    if app:
        jobs = sources.requests_since(start)
        jobs = [job for job in jobs if job["app"] == app["name"]]
        if jobs:
            parts += ["", "== Jobs around the crash =="]
            parts += [f"{job['when']} {job['kind']} {job['status']}: {job['words'][:200]} {job['error']}" for job in jobs]
        if os.path.exists(os.path.join(app["repo"], ".git")):
            files = git(app["repo"], "ls-files", check=False).stdout.splitlines()
            files = [name for name in files if name.endswith(CODE_FILE_ENDINGS)][:200]
            history = git(app["repo"], "log", "--oneline", "-8", check=False).stdout
            parts += ["", f"== {app['name']} repository files ==", "\n".join(files)]
            parts += ["", "== Recent commits ==", history]

    # Say so when there are none: given an empty section, the model invents a "repeat".
    lessons = store.lessons() or "(none yet)"
    parts += ["", "== Lessons from earlier crashes ==", lessons[-8000:]]

    return "\n".join(parts)


def as_list(value):
    """A model answer field as a list of names: the model sometimes gives one string, or nothing."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if item]


def inside(folder, name):
    """The full path of name inside folder, or None when it points anywhere else (.., /, a link out)."""
    folder = os.path.realpath(folder)
    full = os.path.realpath(os.path.join(folder, name))
    if not full.startswith(folder + os.sep):
        return None
    return full


def read_app_files(app, names, limit=80_000):
    """The text of files inside the app's repository; anything outside it is skipped."""
    files = {}
    for name in as_list(names)[:3]:
        full = inside(app["repo"], name)
        if full is None or not os.path.isfile(full):
            continue
        with open(full) as file:
            text = file.read()
        if len(text) <= limit:
            files[name] = text
    return files


def with_code(rca, evidence, app):
    """Second pass: the same question, now with the code that was running."""
    files = read_app_files(app, as_list(rca.get("suspect_files")) + as_list(rca.get("files_to_change")))
    if not files:
        return rca

    request = "\n".join([
        evidence,
        "",
        "== Your first answer ==",
        json.dumps(rca, indent=2),
        "",
        *[f"== {name} ==\n{text}" for name, text in files.items()],
    ])
    second = llm.ask(RCA_PROMPT + "\n\n" + CODE_PROMPT, request, max_tokens=20000, model=config.LLM_RCA_MODEL)
    return second or rca


def draft_fix(incident_id, app, rca):
    """Try a fix on a branch. Returns (status, details) for the report."""
    repo = app["repo"]
    files = read_app_files(app, rca.get("files_to_change", []), limit=120_000)
    if not files:
        return "no fix drafted", "The files to change were not found in the repository."

    request = "\n".join([
        f"Root cause: {rca.get('root_cause', '')}",
        f"Fix idea: {rca.get('fix_idea', '')}",
        "",
        *[f"== {name} ==\n{text}" for name, text in files.items()],
    ])
    reply = llm.ask(FIX_PROMPT, request, max_tokens=24000, model=config.LLM_RCA_MODEL)
    edits = reply.get("edits") or []
    if not isinstance(edits, list) or not all(isinstance(edit, dict) for edit in edits):
        return "no fix drafted", "The model's edits were not in the expected form."
    if not edits:
        return "no fix drafted", "The model did not propose an edit."

    branch = f"doctor/{incident_id}"
    worktree = store.path("worktrees", incident_id)
    try:
        git(repo, "worktree", "add", "-b", branch, worktree, "HEAD")
    except subprocess.SubprocessError as error:
        # Most likely the branch is left from an earlier try: keep it, it may be the only copy.
        return "no fix drafted", f"Could not make a worktree on {branch}: {error}"

    try:
        for edit in edits:
            name = str(edit.get("file", ""))
            # The model's answer decides the path, and the model reads text other people can
            # influence (prompts typed into the apps, log lines). So it may edit only the files
            # it was shown, and only inside the worktree.
            target = inside(worktree, name)
            if name not in files or target is None:
                raise ValueError(f"the model tried to edit {name!r}, which it was not given")
            find = edit.get("find")
            replace = edit.get("replace", "")
            if not isinstance(find, str) or not find or not isinstance(replace, str):
                raise ValueError(f"an edit to {name} had no usable find and replace text")

            with open(target) as file:
                text = file.read()
            if text.count(find) != 1:
                raise ValueError(f"an edit to {name} did not match the file exactly once")
            with open(target, "w") as file:
                file.write(text.replace(find, replace, 1))

        diff = git(worktree, "diff").stdout
        test_command = app.get("test", "").replace("{repo}", repo)
        if test_command and not config.RUN_TESTS:
            test_tail = "(tests not run: DOCTOR_RUN_TESTS is off)"
        elif test_command:
            tests = subprocess.run(shlex.split(test_command), cwd=worktree, capture_output=True, text=True,
                                   timeout=1800)
            test_tail = "\n".join((tests.stdout + tests.stderr).strip().splitlines()[-15:])
            if tests.returncode != 0:
                git(repo, "worktree", "remove", "--force", worktree, check=False)
                git(repo, "branch", "-D", branch, check=False)
                return "fix drafted but its tests failed", f"{reply.get('explanation', '')}\n\n```\n{test_tail}\n```\n\n```diff\n{diff}\n```"
        else:
            test_tail = "(this app has no test command set)"

        git(worktree, "commit", "-qam", f"doctor: {rca.get('title', 'fix')}\n\n{rca.get('root_cause', '')}\n\n"
            f"Drafted by the local LLM for incident {incident_id}; not reviewed yet.")
        git(repo, "worktree", "remove", worktree, check=False)
        details = (f"Branch `{branch}` in {repo}.\n\n{reply.get('explanation', '')}\n\nRisk: {reply.get('risk', '')}"
                   f"\n\nTests:\n```\n{test_tail}\n```\n\n```diff\n{diff}\n```")
        return f"fix ready on branch {branch}", details
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        git(repo, "worktree", "remove", "--force", worktree, check=False)
        git(repo, "branch", "-D", branch, check=False)
        return "no fix drafted", f"The drafted edit could not be applied: {error}"


def investigate(incident):
    """
    One settled incident, start to end. Returns True when it is finished (a
    report was sent, or the GPU stayed busy and the logs were kept) and
    False when it should be tried again.
    """
    incident_id = incident.get("id") or time.strftime("%Y%m%d-%H%M%S", time.localtime(incident["first_seen"]))
    evidence = evidence_for(incident)
    store.write(f"incidents/{incident_id}/logs.txt", evidence)

    try:
        with llm.session(f"root cause of {incident_id}", config.GPU_WAIT_INCIDENT_SECONDS):
            rca = llm.ask(RCA_PROMPT, evidence, max_tokens=20000, model=config.LLM_RCA_MODEL)
            app = sources.app_for_service(incident.get("service"))
            has_repo = app and os.path.exists(os.path.join(app["repo"], ".git"))
            if rca and has_repo:
                rca = with_code(rca, evidence, app)
            fix_status, fix_details = "no fix drafted", "The model judged the cause to be outside the app's code."
            # The yes/no flag and the file list are often left out even when the
            # fix idea names the code; the files it suspected are the fallback.
            rca["files_to_change"] = as_list(rca.get("files_to_change")) or as_list(rca.get("suspect_files"))
            if rca.get("fix_idea") and rca.get("files_to_change") and has_repo:
                fix_status, fix_details = draft_fix(incident_id, app, rca)
    except llm.GpuBusy as error:
        notify.send("Crash report waiting", f"Could not analyse {incident_id}: {error}. The logs are saved.",
                    tags=["hourglass"])
        return True
    except OSError as error:
        log(f"the local LLM could not be reached for {incident_id}: {error}")
        return False

    if not rca:
        log(f"the local LLM gave no usable answer for {incident_id}")
        return False

    evidence_lines = "\n".join(f"- {line}" for line in as_list(rca.get("evidence"))[:6])
    report = "\n".join([
        f"# {rca.get('title', incident_id)}",
        "",
        rca.get("what_happened", ""),
        "",
        f"**Root cause** ({rca.get('confidence', '?')} confidence): {rca.get('root_cause', '')}",
        "",
        "**Evidence**",
        evidence_lines,
        "",
        f"**Lesson:** {rca.get('lesson', '')}",
        f"**Repeat of:** {rca.get('repeat_of_lesson') or 'nothing seen before'}",
        "",
        f"**Already fixed by:** {rca.get('already_fixed_by') or 'nothing yet'}",
        f"**Fix idea:** {rca.get('fix_idea', '')}",
        f"**Fix:** {fix_status}",
    ])
    store.write(f"incidents/{incident_id}/rca.md", report)
    store.write(f"incidents/{incident_id}/rca.json", json.dumps(rca, indent=2))
    store.write(f"incidents/{incident_id}/fix.md", f"# {fix_status}\n\n{fix_details}\n")
    if rca.get("lesson"):
        store.add_lesson(f"{rca['lesson']} (incident {incident_id})")

    message = "\n".join([
        rca.get("what_happened", ""),
        "",
        f"Root cause ({rca.get('confidence', '?')}): {rca.get('root_cause', '')}",
        "",
        f"Fix: {fix_status}. {rca.get('fix_idea', '')}",
        "",
        f"Full report: doctor/data/incidents/{incident_id}",
    ])
    notify.send(f"Root cause: {rca.get('title', incident_id)}", message, tags=["mag"], priority=4)
    log(f"incident {incident_id}: {fix_status}")
    return True
