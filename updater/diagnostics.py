import os
import re
import sys
import threading


_FIELDS = frozenset({
    "pipeline", "stage", "language", "region", "locale", "converter", "prefix", "key",
    "current", "total", "pending", "elapsed_ms", "error_type", "status", "count", "cached", "failures",
    "skipped", "unchanged", "reused", "revision", "action", "scope", "suppressed", "reason",
})
_EVENT = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_LIMITED = {"item.failed": 5, "source.request.failed": 5}
DEBUG_FAIL_FAST_LIMIT = 5
_COUNTS = {}
_LOCK = threading.Lock()


def debug_fail_fast_limit():
    if os.environ.get("MOENOTES_UPDATER_DEBUG") != "1":
        return None
    try:
        limit = int(os.environ.get("MOENOTES_UPDATER_DEBUG_FAIL_FAST", "0"))
    except ValueError:
        return None
    return limit if 1 <= limit <= 100 else None


def summarize_suppression():
    with _LOCK:
        suppressed = [(signature, count - _LIMITED.get(signature[0], 0))
                      for signature, count in _COUNTS.items() if count > _LIMITED.get(signature[0], 0)]
        _COUNTS.clear()
    for signature, count in suppressed:
        event, pipeline, stage, language, region, locale, converter, action, scope, error_type = signature
        print(f"[updater] {event}.summary pipeline={pipeline or '-'} stage={stage or '-'} "
              f"language={language or '-'} region={region or '-'} locale={locale or '-'} "
              f"converter={converter or '-'} action={action or '-'} scope={scope or '-'} "
              f"error_type={error_type or '-'} suppressed={count}", file=sys.stderr, flush=True)


def emit(event, **fields):
    if os.environ.get("MOENOTES_UPDATER_DEBUG") != "1":
        return
    if not isinstance(event, str) or not _EVENT.fullmatch(event):
        event = "invalid-event"
    limit = _LIMITED.get(event)
    signature = None
    count = 0
    if limit is not None:
        signature = (event, *(str(fields.get(name, "")) for name in
                              ("pipeline", "stage", "language", "region", "locale", "converter", "action", "scope", "error_type")))
        with _LOCK:
            count = _COUNTS.get(signature, 0) + 1
            _COUNTS[signature] = count
        if count > limit:
            if count == limit + 1:
                print(f"[updater] {event}.suppressed signature={hash(signature) & 0xffffffff:08x}",
                      file=sys.stderr, flush=True)
            return
    parts = []
    for name, value in fields.items():
        if name not in _FIELDS or value is None:
            continue
        text = "".join("_" if char.isspace() or ord(char) < 32 or ord(char) == 127 else char
                       for char in str(value))
        if name == "reason":
            text = re.sub(r"https?://[^\s]+", "[url]", text, flags=re.IGNORECASE)
            text = re.sub(r"(?i)\b(token|password|secret|authorization|api[_-]?key)\b\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", text)
            text = re.sub(r"(?:/workspace|/tmp|/home)/[^\s,;]+|[A-Za-z]:\\[^\s,;]+", "[path]", text)
        if name in {"key", "prefix"} and any(char in text for char in ":?#@=\\\\"):
            text = "[redacted]"
        if len(text) > 160:
            text = text[:157] + "..."
        parts.append(f"{name}={text}")
    suffix = " " + " ".join(parts) if parts else ""
    print(f"[updater] {event}{suffix}", file=sys.stderr, flush=True)
