"""Converted files in a "processed" folder inside the download folder.

This is the default layout: one tree, but raw downloads and tidy named files
stay apart. It avoids every awkward case that comes of writing output into the
download folder itself - a destination is always under processed/ and a source
never is, so the two can never be the same file - at the cost of one thing
that has to be got right: the scan must not descend into the output folder
while looking for new downloads, or every converted file is indexed twice.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server.library import Library
from stream_server.pipeline import Pipeline

from .fixtures import HAVE_FFMPEG, FakeQbt, generate_video, torrent, write_config


def nested_config(root):
    cfg = write_config(root)
    cfg.library_root = cfg.download_root / "processed"
    cfg.library_root.mkdir(parents=True, exist_ok=True)
    return cfg


class TestTheWalkSkipsTheOutputFolder(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-nested-"))
        self.cfg = nested_config(self.root)
        self.lib = Library(self.cfg, resolver=None)
        self.lib._roots["library"] = self.cfg.library_root

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _touch(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 4096)
        return path

    def test_the_two_roots_are_not_the_same(self):
        self.assertFalse(self.cfg.single_root)

    def test_walking_the_downloads_does_not_enter_the_output_folder(self):
        self._touch(self.cfg.download_root / "Raw.S01E01.mkv")
        self._touch(self.cfg.library_root / "Show" / "Season 01" / "Show - S01E01.mp4")
        found = [parts for parts, _ in self.lib.iter_video_files(self.cfg.download_root)]
        self.assertEqual(found, [("Raw.S01E01.mkv",)])

    def test_walking_the_output_folder_still_finds_its_files(self):
        self._touch(self.cfg.library_root / "Show" / "Season 01" / "Show - S01E01.mp4")
        found = [parts for parts, _ in self.lib.iter_video_files(self.cfg.library_root)]
        self.assertEqual(found, [("Show", "Season 01", "Show - S01E01.mp4")])

    def test_a_converted_file_is_indexed_once(self):
        """Indexed under both labels it would appear twice in the grid, which
        is the bug this layout exists to avoid."""
        self._touch(self.cfg.library_root / "Show" / "Season 01" / "Show - S01E01.mp4")
        self._touch(self.cfg.download_root / "Raw.S01E01.mkv")
        self.assertEqual(self.lib.scan(resolve_online=False), 2)
        paths = sorted(item["path"] for item in self.lib.all_items().values())
        self.assertEqual(len(paths), len(set(paths)))

    def test_an_explicit_exclusion_list_is_honoured(self):
        self._touch(self.cfg.download_root / "keep" / "a.mkv")
        self._touch(self.cfg.download_root / "drop" / "b.mkv")
        found = [parts for parts, _ in self.lib.iter_video_files(
            self.cfg.download_root, exclude=[self.cfg.download_root / "drop"])]
        self.assertEqual(found, [("keep", "a.mkv")])

    def test_excluding_nothing_walks_everything(self):
        self._touch(self.cfg.library_root / "Show" / "x.mp4")
        self._touch(self.cfg.download_root / "y.mkv")
        found = sorted(parts for parts, _ in self.lib.iter_video_files(
            self.cfg.download_root, exclude=[]))
        self.assertEqual(found, [("processed", "Show", "x.mp4"), ("y.mkv",)])


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestProcessingIntoTheNestedFolder(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-nestproc-"))
        self.cfg = nested_config(self.root)
        self.cfg.dry_run = False
        self.cfg.delete_orphans = True
        self.lib = Library(self.cfg, resolver=None)
        self.lib._roots["library"] = self.cfg.library_root
        self.client = FakeQbt()
        self.pipeline = Pipeline(self.cfg, self.lib, self.client)
        self.pipeline._stop.set()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _drain(self, limit=12):
        for _ in range(limit):
            job = self.pipeline._next_pending()
            if not job:
                break
            self.pipeline._process_file(*job)
        self.pipeline._review_groups()

    def test_the_output_lands_under_processed(self):
        generate_video(self.cfg.download_root / "Show.S01E01.mkv", seconds=1)
        self.pipeline._discover()
        self._drain()
        produced = list(self.cfg.library_root.rglob("*.mp4"))
        self.assertEqual(len(produced), 1, produced)
        self.assertIn("processed", produced[0].parts)

    def test_the_original_is_removed_and_the_output_kept(self):
        generate_video(self.cfg.download_root / "Show.S01E02.mkv", seconds=1)
        self.pipeline._discover()
        self._drain()
        self.assertEqual(list(self.cfg.download_root.glob("*.mkv")), [])
        self.assertEqual(len(list(self.cfg.library_root.rglob("*.mp4"))), 1)

    def test_the_output_is_never_queued_as_new_work(self):
        generate_video(self.cfg.download_root / "Show.S01E03.mkv", seconds=1)
        self.pipeline._discover()
        self._drain()
        before = sorted(self.cfg.library_root.rglob("*.mp4"))
        for _ in range(3):
            self.pipeline._discover()
            self.assertIsNone(self.pipeline._next_pending())
        self.assertEqual(sorted(self.cfg.library_root.rglob("*.mp4")), before)

    def test_a_torrent_is_cleaned_up_normally(self):
        content = self.cfg.download_root / "Show.S02.1080p-GRP"
        generate_video(content / "Show.S02E01.mkv", seconds=1)
        self.client.torrent_list.append(torrent("Show S02", content))
        self.pipeline._discover()
        self._drain()
        self.assertEqual(len(self.client.deleted), 1)
        self.assertEqual(len(list(self.cfg.library_root.rglob("*.mp4"))), 1)

    def test_no_file_is_ever_its_own_destination(self):
        """The reason this layout needs none of the same-folder special cases."""
        generate_video(self.cfg.download_root / "Show.S03E01.mkv", seconds=1)
        self.pipeline._discover()
        job = self.pipeline._next_pending()
        source = Path(job[1])
        vid = self.pipeline._index_source(source)
        record = self.lib.get(vid) or {}
        dest = self.pipeline._dest_for(source, record)
        self.assertFalse(self.pipeline._same_file(dest, source))
