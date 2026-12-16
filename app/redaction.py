"""Process-local redaction for diagnostics and persisted scanner evidence."""

from threading import Lock
from urllib.parse import quote, quote_plus

_spellings = set()
_lock = Lock()


def remember(*values):
    with _lock:
        for value in values:
            if isinstance(value, str) and value:
                _spellings.update((value, quote(value, safe=""), quote_plus(value)))


def redact(message):
    """Use for trusted message templates. Provider error bodies are discarded separately."""
    with _lock:
        spellings = sorted(_spellings, key=len, reverse=True)
    for value in spellings:
        message = message.replace(value, "[REDACTED]")
    return message


def scrub(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {scrub(key): scrub(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(item) for item in value]
    return value
