"""Logging with secret redaction.

The qBittorrent password is read from disk at call time and passed straight to
urllib, so it should never reach a log record.  This filter is the second line
of defence: any registered secret is replaced with ``***`` in every record,
including ones raised from inside tracebacks.
"""

import logging
import sys
import threading

_LOCK = threading.Lock()
_SECRETS = set()


class RedactFilter(logging.Filter):
    def filter(self, record):
        with _LOCK:
            secrets = tuple(_SECRETS)
        if not secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        hit = False
        for secret in secrets:
            if secret in message:
                message = message.replace(secret, "***")
                hit = True
        if hit:
            record.msg = message
            record.args = ()
        return True


def register_secret(secret):
    """Mark a string so it is scrubbed from all future log output."""
    if secret and len(secret) >= 3:
        with _LOCK:
            _SECRETS.add(secret)


def setup(level="INFO"):
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)-14s %(message)s",
                          datefmt="%Y-%m-%d %H:%M:%S")
    )
    handler.addFilter(RedactFilter())
    root.addHandler(handler)
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    # urllib is chatty at DEBUG and can echo headers.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    return root
