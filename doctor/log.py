"""One-line log messages to stdout (systemd keeps them in the journal)."""


def log(message):
    print(f"[doctor] {message}", flush=True)
