"""Atomic JSON storage: the continue-watching data lives here."""

import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from stream_server.store import Flusher, JsonStore


class TestJsonStore(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-store-"))
        self.path = self.root / "progress.json"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_missing_file_starts_from_default(self):
        store = JsonStore(self.path, default={})
        self.assertEqual(store.data, {})
        self.assertFalse(self.path.exists())

    def test_write_is_atomic_and_readable(self):
        store = JsonStore(self.path, default={}, min_interval=0)
        with store.mutate() as data:
            data["abc123"] = {"position": 12.5, "duration": 100.0}
        self.assertTrue(store.flush(force=True))
        loaded = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["abc123"]["position"], 12.5)

    def test_no_temp_file_is_left_behind(self):
        store = JsonStore(self.path, default={}, min_interval=0)
        with store.mutate() as data:
            data["x"] = 1
        store.flush(force=True)
        leftovers = [p.name for p in self.root.iterdir() if p.name != "progress.json"]
        self.assertEqual(leftovers, [])

    def test_clean_store_does_not_write(self):
        store = JsonStore(self.path, default={}, min_interval=0)
        self.assertFalse(store.flush(force=True))

    def test_debounce_holds_writes_back(self):
        store = JsonStore(self.path, default={}, min_interval=60)
        with store.mutate() as data:
            data["a"] = 1
        self.assertTrue(store.flush(force=True))   # first write goes through
        with store.mutate() as data:
            data["b"] = 2
        self.assertFalse(store.flush(), "second write should be debounced")
        self.assertTrue(store.flush(force=True), "force must override the debounce")
        self.assertIn("b", json.loads(self.path.read_text(encoding="utf-8")))

    def test_dirty_flag_survives_a_debounced_flush(self):
        store = JsonStore(self.path, default={}, min_interval=60)
        with store.mutate() as data:
            data["a"] = 1
        store.flush(force=True)
        with store.mutate() as data:
            data["b"] = 2
        store.flush()                 # refused by the debounce
        store.flush(force=True)       # must still have the pending change
        self.assertEqual(
            json.loads(self.path.read_text(encoding="utf-8")), {"a": 1, "b": 2})

    def test_reload_sees_persisted_data(self):
        store = JsonStore(self.path, default={}, min_interval=0)
        with store.mutate() as data:
            data["vid"] = {"position": 7}
        store.flush(force=True)
        again = JsonStore(self.path, default={})
        self.assertEqual(again.data["vid"]["position"], 7)

    def test_corrupt_file_is_quarantined_not_fatal(self):
        self.path.write_text("{not json at all", encoding="utf-8")
        store = JsonStore(self.path, default={})
        self.assertEqual(store.data, {})
        quarantined = list(self.root.glob("progress.json.corrupt.*"))
        self.assertEqual(len(quarantined), 1)
        self.assertIn("not json", quarantined[0].read_text(encoding="utf-8"))

    def test_wrong_top_level_type_is_quarantined(self):
        self.path.write_text("[1, 2, 3]", encoding="utf-8")
        store = JsonStore(self.path, default={})
        self.assertEqual(store.data, {})
        self.assertEqual(len(list(self.root.glob("progress.json.corrupt.*"))), 1)

    def test_truncated_file_recovers(self):
        self.path.write_text('{"a": {"position": 1', encoding="utf-8")
        store = JsonStore(self.path, default={})
        self.assertEqual(store.data, {})

    def test_snapshot_is_a_copy(self):
        store = JsonStore(self.path, default={}, min_interval=0)
        with store.mutate() as data:
            data["a"] = {"n": 1}
        snapshot = store.snapshot()
        snapshot["a"]["n"] = 99
        self.assertEqual(store.data["a"]["n"], 1)

    def test_concurrent_writers_do_not_tear_the_file(self):
        store = JsonStore(self.path, default={}, min_interval=0)
        errors = []

        def worker(index):
            try:
                for i in range(40):
                    with store.mutate() as data:
                        data[f"vid{index}"] = {"position": i}
                    store.flush(force=True)
            except Exception as exc:          # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
        with self.assertNoLogs("store", level="ERROR"):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(errors, [])
        loaded = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(loaded), 6)

    def test_readers_never_see_a_partial_file(self):
        """Hammer the file with reads while it is rewritten repeatedly."""
        store = JsonStore(self.path, default={}, min_interval=0)
        with store.mutate() as data:
            data["seed"] = {"position": 0}
        store.flush(force=True)

        stop = threading.Event()
        failures = []

        def reader():
            while not stop.is_set():
                try:
                    json.loads(self.path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    failures.append("file briefly vanished")
                except ValueError:
                    failures.append("read a partial file")

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            for i in range(60):
                with store.mutate() as data:
                    data["seed"] = {"position": i, "pad": "x" * 2000}
                store.flush(force=True)
        finally:
            stop.set()
            thread.join(timeout=5)
        self.assertEqual(failures, [])


class TestFlusher(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-flusher-"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_stop_persists_everything(self):
        first = JsonStore(self.root / "a.json", default={}, min_interval=600)
        second = JsonStore(self.root / "b.json", default={}, min_interval=600)
        with first.mutate() as data:
            data["x"] = 1
        with second.mutate() as data:
            data["y"] = 2

        flusher = Flusher([first, second], interval=0.05)
        flusher.start()
        flusher.stop()

        self.assertEqual(json.loads((self.root / "a.json").read_text()), {"x": 1})
        self.assertEqual(json.loads((self.root / "b.json").read_text()), {"y": 2})

    def test_periodic_flush_runs(self):
        store = JsonStore(self.root / "c.json", default={}, min_interval=0)
        flusher = Flusher([store], interval=0.05)
        flusher.start()
        try:
            with store.mutate() as data:
                data["k"] = "v"
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not (self.root / "c.json").exists():
                time.sleep(0.05)
            self.assertTrue((self.root / "c.json").exists())
        finally:
            flusher.stop()


if __name__ == "__main__":
    unittest.main()
