"""
The local LLM, used the way every GPU app on this machine agrees to:

- hold the shared GPU lock while the model is in use, so no picture or video
  job loads at the same time (two big GPU users at once can wedge the driver);
- unload the model afterwards only if our own call is what loaded it.
"""

import contextlib
import fcntl
import json
import os
import re
import time
import urllib.parse
import urllib.request

from doctor import config
from doctor.log import log


class GpuBusy(Exception):
    """The GPU stayed busy for longer than we were willing to wait."""


@contextlib.contextmanager
def gpu_lock(what, wait_seconds):
    """Hold the shared GPU lock, waiting up to wait_seconds for it."""
    os.makedirs(os.path.dirname(config.GPU_LOCK_FILE), exist_ok=True)
    deadline = time.time() + wait_seconds
    with open(config.GPU_LOCK_FILE, "a+") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    raise GpuBusy(f"the GPU was busy for {wait_seconds / 60:.0f} minutes")

                time.sleep(30)

        # A note left by an earlier doctor run that died holding the lock: the
        # models it loaded are ours to unload this time.
        lock.seek(0)
        previous = find_json(lock.read())
        inherited = previous.get("app") == "doctor" and not process_alive(previous.get("pid"))

        # The note other apps show while they wait for us.
        lock.seek(0)
        lock.truncate()
        lock.write(json.dumps({"app": "doctor", "what": what, "pid": os.getpid(), "since": time.time()}))
        lock.flush()
        try:
            yield inherited
        finally:
            lock.seek(0)
            lock.truncate()
            lock.flush()


def process_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    return True


def loaded_models():
    """The models llama-swap has loaded now, or None if it can't be asked."""
    try:
        with urllib.request.urlopen(config.LLM_STATUS_URL, timeout=10) as reply:
            running = json.load(reply).get("running", [])
    except (OSError, ValueError):
        return None

    return [entry.get("model", "") for entry in running]


def unload_if_we_loaded_it(loaded_before):
    """Unload our models that were not loaded before our calls; never anything else."""
    if loaded_before is None:
        log("could not tell what llama-swap had loaded before; leaving it alone")
        return

    ours = {config.LLM_MODEL, config.LLM_RCA_MODEL}
    loaded_now = loaded_models() or []
    for model in loaded_now:
        if model not in ours or model in loaded_before:
            continue

        log(f"unloading {model}: our own call loaded it")
        url = f"{config.LLM_MODEL_UNLOAD_URL}/{urllib.parse.quote(model)}"
        try:
            urllib.request.urlopen(urllib.request.Request(url, method="POST"), timeout=60).read()
        except OSError as error:
            log(f"unloading {model} failed: {error}")


def ask(system_prompt, user_text, max_tokens=3000, model=None):
    """One JSON-mode chat turn; returns the reply as a dict ({} if it was not JSON)."""
    body = {
        "model": model or config.LLM_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
        "temperature": 0.2,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    request = urllib.request.Request(
        config.LLM_URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=config.LLM_TIMEOUT_SECONDS) as reply:
        text = json.load(reply)["choices"][0]["message"]["content"]

    return find_json(text)


def find_json(text):
    """The first {...} object in the text, or {}."""
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return {}

    try:
        return json.loads(match.group(0))
    except ValueError:
        return {}


@contextlib.contextmanager
def session(what, wait_seconds):
    """Everything between entering and leaving may call ask(); the GPU is ours."""
    with gpu_lock(what, wait_seconds) as inherited:
        loaded_before = loaded_models()
        if inherited and loaded_before is not None:
            ours = {config.LLM_MODEL, config.LLM_RCA_MODEL}
            loaded_before = [model for model in loaded_before if model not in ours]
        try:
            yield
        finally:
            unload_if_we_loaded_it(loaded_before)
