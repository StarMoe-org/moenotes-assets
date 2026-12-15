import os
import re
import sys


_FIELDS = frozenset({
    "pipeline", "stage", "language", "region", "locale", "converter", "prefix", "key",
    "current", "total", "elapsed_ms", "error_type", "status", "count", "cached", "failures",
    "skipped", "unchanged", "reused", "revision", "action", "scope",
})
_EVENT = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")


def emit(event, **fields):
    if os.environ.get("MOENOTES_UPDATER_DEBUG") != "1":
        return
    if not isinstance(event, str) or not _EVENT.fullmatch(event):
        event = "invalid-event"
    parts = []
    for name, value in fields.items():
        if name not in _FIELDS or value is None:
            continue
        text = "".join("_" if char.isspace() or ord(char) < 32 or ord(char) == 127 else char
                       for char in str(value))
        if name in {"key", "prefix"} and any(char in text for char in ":?#@=\\\\"):
            text = "[redacted]"
        if len(text) > 160:
            text = text[:157] + "..."
        parts.append(f"{name}={text}")
    suffix = " " + " ".join(parts) if parts else ""
    print(f"[updater] {event}{suffix}", file=sys.stderr, flush=True)
