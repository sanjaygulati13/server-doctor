# The machine (example)

Copy this file to MACHINE.md and describe your own machine. doctor gives it to
the local model with every crash report, next to the crashed app's own
ARCHITECTURE.md (or README.md). The model finds root causes much more often
when it knows what else runs on the machine and what went wrong before.

MACHINE.md is in .gitignore: it describes your services and network, so keep
it out of any public repository.

Everything below is a made up example.

## Hardware

- One GPU with 24 GB of VRAM.
- 32 GB RAM, 8 GB swap. About 12 GB of RAM is free on a normal day.
- Ubuntu 24.04 with a persistent journal.

## GPU rules

1. One big GPU process at a time. Two processes loading big models at once
   can fault the driver and take the machine down.
2. Every GPU app takes the shared lock `~/.cache/gpu.lock` (flock) and writes
   a note `{app, what, pid, since}` into it. The kernel frees the lock when
   the holder dies, but the note stays; a note whose pid is dead is stale.
3. The LLM server (:8080) unloads a model after 10 idle minutes. Apps unload
   only a model their own call loaded.

## Apps that use the GPU

| Service | Folder | Port | What it loads |
|---|---|---|---|
| llm-server (system) | /opt/llm | 8080 | a 14B model, 12 GB VRAM |
| image-app | ~/apps/image-app | 5000 | an image model, 10 GB VRAM |

## Other services

| Service | Folder | Port / note |
|---|---|---|
| doctor-watch | ~/apps/doctor | this crash watcher |
| notes-app | ~/apps/notes | 5010, no GPU |

## Known problems

- notes-app logs a warning about a missing cache folder at start. Harmless.

## Crashes seen before

| When | What | Cause | Fix |
|---|---|---|---|
| 2026-01-10 | image-app killed for memory | the model was built in CPU RAM before moving to the GPU | load it straight onto the GPU |
| 2026-01-20 | GPU driver reset | image-app loaded while the LLM filled the card | image-app waits for the GPU lock |
