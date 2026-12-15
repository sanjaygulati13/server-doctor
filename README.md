# doctor

doctor watches a Linux server for crashes and errors. When a watched app
crashes, logs an error, runs out of memory, hits a GPU driver fault or stops
answering, doctor collects the logs, asks a local LLM for the root cause, and
sends the answer to your phone. Each night it also sends a short note: what was asked
more than once, what should be automated, and what problems are building up.

I run several AI apps on one GPU at home, and they crashed regularly. I was
reading the system logs by hand to find out why. Now doctor does that and sends
me the cause.

doctor only reads logs and suggests changes. It never restarts, merges, pushes
or deploys anything. When it drafts a fix, the fix stays on a git branch
(`doctor/<incident>`) until you review it.

Everything runs on your own machine. No cloud service sees your logs.

## What you need

- Linux with systemd, and read access to the journal (your user in the
  `systemd-journal` or `adm` group, so the kernel log can be read).
- Python 3.10 or newer. doctor uses only the standard library.
- A local LLM behind an OpenAI compatible chat API (llama-swap, llama.cpp,
  vLLM, Ollama). A model with a long context works best. I use a 27B Qwen
  model with thinking turned on.
- Optional: [ntfy](https://ntfy.sh) for phone messages, Docker for watching
  containers, git for drafted fixes.

## Install

```bash
git clone https://github.com/sanjaygulati13/server-doctor.git ~/doctor
cd ~/doctor
cp .env.example .env                # set NTFY_URL, LLM_URL and the models
cp MACHINE.example.md MACHINE.md    # describe your machine
./install.sh                        # installs the systemd user services
python3 -m doctor.services add my-app
```

Try a review without waiting for the night:

```bash
python3 -m doctor.nightly --force
python3 -m doctor.weekly --force
```

Tests (need pytest; the GPU, the LLM and the phone are faked):

```bash
python3 -m pytest -q tests
```

## How it works

| Part | When | What you get on the phone |
|---|---|---|
| `doctor-watch.service` | always running | "Crash: my-app" or "Error: my-app" at once, then "Root cause: ..." |
| `doctor-nightly.timer` | 02:30, only on days with activity | "Nightly: ..." with up to 8 lines of proposals |
| `doctor-weekly.timer` | Saturday 09:00 | "Weekly roundup": the week's proposals and fix branches, ranked |

### A crash or an error

1. The watcher follows the journal and the kernel log, and Docker events.
   For a watched service, any of these opens an incident:
   - an OOM kill, a GPU driver fault ("device wedged", "GPU reset"), or a
     service that fails with a signal;
   - a service that exits with an error code;
   - a Python traceback in its log, even if the service keeps running
     (reported as "Error", at lower priority);
   - a health check that fails 5 times in a row while the service runs
     (reported as "Not answering").

   Log lines from the next 90 seconds are added to the same incident.
2. A short message goes to your phone at once.
3. doctor collects the service log from 15 minutes before, the kernel's GPU
   and memory lines, the free memory at that moment, the jobs around the crash, the app's
   files and recent commits, your machine notes (MACHINE.md), the app's own
   ARCHITECTURE.md or README, and the lessons from earlier crashes.
4. It waits for the shared GPU lock (the LLM runs on the same GPU), asks the
   LLM for the root cause, then asks again with the code of the files that
   were running. It writes a one line lesson into `data/lessons.md`. Later
   reports read these lessons, so a repeat of an old crash is reported as a
   repeat.
5. When the cause is in one of your apps (`DOCTOR_APPS`), the LLM drafts the
   smallest edit. doctor applies it in a separate git worktree and commits it
   on `doctor/<incident>`. The app's own working copy is never touched.

The answers are much better when the model has context. Without a
description of the machine and the app, the model often blames the wrong
thing. With MACHINE.md and an ARCHITECTURE.md for the app, it usually finds the
real cause.

### Each night

Only on days with requests, warnings or crashes. The LLM reads what you asked
the apps for (their job files), what failed, the warnings and the last 7
nights' notes, and writes `data/nightly/<date>.md`. A critical item is sent at
high priority.

### Health checks

A crash shows up in the logs. An app that still runs but has stopped answering
does not, and systemd will not restart it. So the watcher calls each address
in `DOCTOR_HEALTH` once a minute. Any answer below HTTP 500 counts as alive.
After 5 misses in a row it opens a "hang" incident, and when the app answers
again a short "Answering again" message follows.

## Settings

All settings are in `.env`; `.env.example` lists them with comments. The main ones:

| Setting | What it does |
|---|---|
| `NTFY_URL`, `NTFY_TOKEN` | where phone messages go |
| `LLM_URL`, `LLM_MODEL`, `LLM_RCA_MODEL` | the local LLM |
| `GPU_LOCK_FILE` | the flock file your GPU apps share |
| `DOCTOR_WATCH` | which services to watch (default: only kernel GPU faults) |
| `DOCTOR_APPS` | your apps: repository, job files, test command |
| `DOCTOR_HEALTH` | health check address per service |
| `DOCTOR_RUN_TESTS` | run an app's tests on a drafted fix (default off) |

Change the watch list with:

```bash
python3 -m doctor.services                  # what is watched, and what else runs
python3 -m doctor.services add my-app       # a unit, container:<name>, kernel, or *
python3 -m doctor.services remove my-app
```

## Safety

- doctor never restarts, deletes, merges, pushes or deploys anything.
- A drafted fix may only change files the model was shown, inside the app's
  repository, and only in a separate worktree.
- `DOCTOR_RUN_TESTS=1` runs the app's tests on the drafted fix. That runs code
  the model wrote, with your user's rights. The model reads text other people
  can influence (prompts typed into your apps, log lines), so turn this on only
  if you are comfortable with that.
- Phone messages contain log lines and the prompts people typed into your
  apps. Use a private ntfy topic or your own ntfy server.
- The LLM is used only while holding the shared GPU lock, and a model is
  unloaded afterwards only if doctor's own call loaded it.
- The watcher is small (`MemoryMax=768M`, low priority), restarts itself
  through the systemd watchdog, and keeps its queue on disk, so crashes that
  reboot the machine are still reported after the reboot.
- It sends at most one report a day for the same kind of problem in the same
  service.

## Files

```
data/lessons.md               what not to do again, one line per root cause
data/incidents/<id>/          logs.txt (what the LLM saw), rca.md, fix.md
data/nightly/<date>.md        that night's proposals
data/weekly/<year-week>.md    the Saturday list
```

## License

MIT

## Credits

The idea and the design of doctor are mine. Claude, Anthropic's AI
assistant, wrote the code and the tests through Claude Code, and helped me
check it before I made it public. I could not have built it without that help.
