"""Atomic, debounced JSON storage.

Writes go to a temp file in the *same* directory, are fsynced, then renamed
over the target with os.replace, which is atomic on POSIX.  A reader therefore
sees either the old file or the new one, never a half-written one.

Writes are debounced: the browser posts a playback position every few seconds
and an fsync per post would hammer the Pi's SD card.  Callers mutate freely and
a background flusher persists at most once per ``min_interval``.
"""

import copy
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger("store")


class JsonStore:
    def __init__(self, path, default=None, min_interval=10.0):
        self.path = Path(path)
        self._default = default if default is not None else {}
        self.min_interval = float(min_interval)
        self._lock = threading.RLock()
        # Serialising the actual disk write separately from the data lock keeps
        # mutators (a playback position arriving over HTTP) from blocking on an
        # fsync, while still letting only one writer near the temp file.
        self._io_lock = threading.Lock()
        self._dirty = False
        self._last_write = 0.0
        self._seq = 0
        self._written_seq = 0
        self.data = self._load()

    def _load(self):
        if not self.path.exists():
            return copy.deepcopy(self._default)
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, type(self._default)):
                raise ValueError("unexpected top-level type")
            return data
        except (OSError, ValueError) as exc:
            # Never let a corrupt state file take the server down.  Quarantine
            # it so it can be inspected, and start clean.
            backup = self.path.with_name(f"{self.path.name}.corrupt.{int(time.time())}")
            try:
                self.path.replace(backup)
                log.error("%s is unreadable (%s); moved to %s", self.path.name, exc, backup.name)
            except OSError:
                log.error("%s is unreadable (%s) and could not be moved", self.path.name, exc)
            return copy.deepcopy(self._default)

    @contextmanager
    def mutate(self):
        """Hold the lock, hand out the live object, mark dirty on exit."""
        with self._lock:
            yield self.data
            self._dirty = True

    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self.data)

    def flush(self, force=False):
        """Persist if dirty and the debounce window has passed."""
        with self._lock:
            if not self._dirty:
                return False
            now = time.monotonic()
            if not force and (now - self._last_write) < self.min_interval:
                return False
            payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
            self._dirty = False
            self._last_write = now
            self._seq += 1
            seq = self._seq

        with self._io_lock:
            if seq < self._written_seq:
                # A newer snapshot already reached disk; this one is stale.
                return False
            try:
                self._write_atomic(payload)
                self._written_seq = seq
                return True
            except OSError as exc:
                log.error("could not write %s: %s", self.path, exc)
                with self._lock:
                    self._dirty = True
                return False

    def _write_atomic(self, payload):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A unique temp name means two writers can never clobber each other's
        # partial file, even if the io lock is ever bypassed.
        tmp = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{threading.get_ident():x}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        os.replace(tmp, self.path)
        # fsync the directory so the rename itself survives a power cut.
        try:
            dirfd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except OSError:
            pass


class Flusher(threading.Thread):
    """Periodically flushes a set of stores; flushes all of them on stop."""

    def __init__(self, stores, interval=5.0):
        super().__init__(name="flusher", daemon=True)
        self.stores = list(stores)
        self.interval = interval
        self._stop = threading.Event()

    def run(self):
        while not self._stop.wait(self.interval):
            for store in self.stores:
                store.flush()

    def stop(self):
        self._stop.set()
        for store in self.stores:
            store.flush(force=True)
