"""Finished files written into the download folder.

This is the "one copy, one place" layout: library_root is the download folder.
It puts a produced file exactly where the pipeline looks for work, so the two
failure modes it has to be proof against are converting its own output forever,
and - the one that loses data - deleting a file that is its own output.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server import media
from stream_server.library import Library
from stream_server.pipeline import (FILE_DONE, GROUP_CLEANED, Pipeline,
                                    safe_component)

from .fixtures import HAVE_FFMPEG, FakeQbt, generate_video, torrent, write_config, settled_videos


def single_root_config(root):
    cfg = write_config(root)
    cfg.library_root = cfg.download_root
    return cfg


class TestRootCollapsing(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-single-"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_two_folders_are_two_roots(self):
        cfg = write_config(self.root)
        self.assertFalse(cfg.single_root)
        self.assertEqual(set(Library(cfg, resolver=None)._roots),
                         {"library", "downloads"})

    def test_one_folder_is_one_root(self):
        """Indexed under both labels, every file would appear twice."""
        cfg = single_root_config(self.root)
        self.assertTrue(cfg.single_root)
        self.assertEqual(set(Library(cfg, resolver=None)._roots), {"library"})

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
    def test_a_file_is_indexed_once(self):
        cfg = single_root_config(self.root)
        generate_video(cfg.download_root / "Show.S01E01.mkv", seconds=1)
        lib = Library(cfg, resolver=None)
        self.assertEqual(lib.scan(resolve_online=False), 1)
        self.assertEqual(len(lib.all_items()), 1)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
    def test_the_pipeline_and_the_scan_agree_on_the_id(self):
        """They must, or the scan deletes the record the pipeline is using."""
        cfg = single_root_config(self.root)
        source = generate_video(cfg.download_root / "Show.S01E01.mkv", seconds=1)
        lib = Library(cfg, resolver=None)
        lib.scan(resolve_online=False)
        scanned = next(iter(lib.all_items()))
        pipeline = Pipeline(cfg, lib, FakeQbt())
        pipeline._stop.set()
        self.assertEqual(pipeline._index_source(source), scanned)

    def test_a_path_outside_every_root_has_no_id(self):
        cfg = write_config(self.root)
        lib = Library(cfg, resolver=None)
        self.assertIsNone(lib.vid_for(self.root / "elsewhere" / "x.mkv"))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestNoReprocessingLoop(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-loop-"))
        self.cfg = single_root_config(self.root)
        self.lib = Library(self.cfg, resolver=None)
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

    def test_the_output_is_not_discovered_as_new_work(self):
        content = self.cfg.download_root / "Show.S01E01.1080p"
        generate_video(content / "Show.S01E01.mkv", seconds=1)
        self.client.torrent_list.append(torrent("Show S01E01", content))

        self.pipeline._discover()
        self._drain()
        outputs = settled_videos(self.cfg.download_root)
        self.assertEqual(len(outputs), 1, outputs)

        # A second sweep must find nothing to do, however many times it runs.
        for _ in range(3):
            self.pipeline._discover()
            self.assertIsNone(self.pipeline._next_pending(),
                              "the pipeline queued its own output")
        self.assertEqual(settled_videos(self.cfg.download_root), outputs)

    def test_produced_files_are_marked(self):
        generate_video(self.cfg.download_root / "Show.S02E01.mkv", seconds=1)
        self.pipeline._discover()
        self._drain()
        produced = [item for item in self.lib.all_items().values()
                    if item.get("produced")]
        self.assertEqual(len(produced), 1)
        self.assertTrue(self.pipeline._is_produced(produced[0]["path"]))

    def test_a_source_is_not_marked_as_produced(self):
        source = generate_video(self.cfg.download_root / "Raw.S01E01.mkv", seconds=1)
        self.lib.scan(resolve_online=False)
        self.assertFalse(self.pipeline._is_produced(source))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestNeverDeletesItsOwnOutput(unittest.TestCase):
    """The failure that would actually lose the episode."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-selfdel-"))
        self.cfg = single_root_config(self.root)
        self.cfg.dry_run = False
        self.cfg.delete_orphans = True
        self.lib = Library(self.cfg, resolver=None)
        self.pipeline = Pipeline(self.cfg, self.lib, FakeQbt())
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

    def test_the_settled_file_survives_cleanup(self):
        """One video, under its library name, and cleanup did not eat it.

        The file is checked by where it ended up rather than by extension:
        audio that already plays is moved rather than rewritten, so the one
        surviving copy keeps the container it arrived in.
        """
        source = self.cfg.download_root / "Show.S01E01.mkv"
        generate_video(source, seconds=1)
        self.pipeline._discover()
        self._drain()
        outputs = settled_videos(self.cfg.download_root)
        self.assertEqual(len(outputs), 1, outputs)
        self.assertTrue(outputs[0].is_file(), "cleanup deleted the output")
        self.assertEqual(outputs[0].parent.name, "Season 01")
        self.assertTrue(outputs[0].name.startswith("Show - S01E01"),
                        outputs[0].name)
        self.assertFalse(source.exists(),
                         "the scene-named original is still sitting there")

    def test_a_file_that_already_plays_is_moved_not_rewritten(self):
        """The same bytes, in the right place: no rewrite happened at all."""
        source = self.cfg.download_root / "Show.S01E02.mkv"
        generate_video(source, seconds=1, acodec="aac")
        before = source.read_bytes()
        self.pipeline._discover()
        self._drain()
        outputs = settled_videos(self.cfg.download_root)
        self.assertEqual(len(outputs), 1, outputs)
        self.assertEqual(outputs[0].suffix, ".mkv", "it was rewritten anyway")
        self.assertEqual(outputs[0].read_bytes(), before,
                         "the file was not moved but rebuilt")

    def test_a_file_already_at_its_destination_is_left_alone(self):
        """Its own output path is itself; remuxing would overwrite it and
        cleanup would then delete it."""
        lib_name = safe_component("Show") 
        dest = (self.cfg.library_root / lib_name / "Season 01"
                / "Show - S01E01.mp4")
        generate_video(dest, seconds=1)
        before = dest.read_bytes()
        self.lib.scan(resolve_online=False)
        self.pipeline._discover()
        self._drain()
        self.assertTrue(dest.is_file(), "deleted a file that was already in place")
        self.assertEqual(dest.read_bytes(), before, "rewrote it needlessly")

    def test_that_file_is_still_marked_done_and_playable(self):
        dest = (self.cfg.library_root / "Show" / "Season 01"
                / "Show - S01E01.mp4")
        generate_video(dest, seconds=1)
        self.lib.scan(resolve_online=False)
        self.pipeline._discover()
        self._drain()
        group = next(iter(self.pipeline.state.snapshot()["groups"].values()))
        entry = next(iter(group["files"].values()))
        self.assertEqual(entry["status"], FILE_DONE)
        self.assertEqual(entry["reason"], "already in place")
        self.assertEqual(group["state"], GROUP_CLEANED)
        self.assertIsNotNone(self.lib.path_for(entry["out_vid"]))

    def test_a_torrent_holding_its_own_output_is_not_removed(self):
        """Removing a torrent takes its whole payload, output included."""
        content = self.cfg.download_root / "Show" / "Season 01"
        generate_video(content / "Show - S01E01.mp4", seconds=1)
        generate_video(content / "Show.S01E02.mkv", seconds=1)
        client = FakeQbt()
        client.torrent_list.append(torrent("Show S01", content))
        pipeline = Pipeline(self.cfg, self.lib, client)
        pipeline._stop.set()
        pipeline._discover()
        for _ in range(12):
            job = pipeline._next_pending()
            if not job:
                break
            pipeline._process_file(*job)
        pipeline._review_groups()
        self.assertEqual(client.deleted, [], "removed a torrent holding the output")
        self.assertTrue((content / "Show - S01E01.mp4").is_file())

    def test_a_moved_sibling_does_not_unpin_the_torrent(self):
        """The combination that matters: one file moved out of the payload,
        another still sitting in it as its own output.  Judging this by how
        many files are left to delete says "nothing to delete, drop the
        torrent" - and dropping it takes the payload, output included.
        """
        content = self.cfg.download_root / "Show" / "Season 01"
        generate_video(content / "Show - S01E01.mp4", seconds=1, acodec="aac")
        generate_video(content / "Show.S01E02.mkv", seconds=1, acodec="aac")
        client = FakeQbt()
        client.torrent_list.append(torrent("Show S01", content))
        pipeline = Pipeline(self.cfg, self.lib, client)
        pipeline._stop.set()
        pipeline._discover()
        for _ in range(12):
            job = pipeline._next_pending()
            if not job:
                break
            pipeline._process_file(*job)
        pipeline._review_groups()

        self.assertEqual(client.deleted, [],
                         "a moved sibling let the torrent be removed")
        self.assertTrue((content / "Show - S01E01.mp4").is_file(),
                        "the in-place output was put at risk")
