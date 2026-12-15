"""Readable messages to the phone through ntfy. Never raises."""

import json
import urllib.parse
import urllib.request

from doctor import config
from doctor.log import log

# ntfy cuts messages at 4096 bytes; leave room for the closing line.
MAX_MESSAGE_BYTES = 3800


def shorten(text, limit=MAX_MESSAGE_BYTES):
    encoded = text.encode()
    if len(encoded) <= limit:
        return text

    return encoded[:limit].decode(errors="ignore").rstrip() + "\n…(the full report is on the server)"


def send(title, message, tags=(), priority=3):
    if not config.NTFY_URL:
        log(f"no NTFY_URL; would have sent: {title}")
        return

    parts = urllib.parse.urlsplit(config.NTFY_URL)
    body = {
        "topic": parts.path.strip("/"),
        "title": title,
        "message": shorten(message),
        "tags": list(tags),
        "priority": priority,
        "markdown": True,
    }
    headers = {"Content-Type": "application/json"}
    if config.NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {config.NTFY_TOKEN}"

    request = urllib.request.Request(
        f"{parts.scheme}://{parts.netloc}/",
        data=json.dumps(body).encode(),
        headers=headers,
    )
    try:
        urllib.request.urlopen(request, timeout=20).read()
    except OSError as error:
        log(f"could not send to ntfy: {error}")
