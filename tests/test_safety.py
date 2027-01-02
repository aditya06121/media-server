"""Deletion safety rules.

These are the tests that matter most: everything else can be fixed later, but a
wrong answer here loses someone's files.  The pipeline is driven step by step
rather than through its thread, so each decision is observable.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server import media
from stream_server.library import (STATUS_MAY_NOT_PLAY, STATUS_PROCESSING,
                                   STATUS_READY, STATUS_SOURCE, Library)
from stream_server.pipeline import (FILE_DONE, FILE_FAILED, FILE_FLAGGED,
                                    FILE_PENDING, GROUP_ACTIVE, GROUP_CLEANED,
                                    GROUP_RETAINED, Pipeline, safe_component)

from .fixtures import HAVE_FFMPEG, FakeQbt, generate_video, torrent, write_config, settled_videos


class PipelineCase(unittest.TestCase):
    """Builds a throwaway tree with a torrent full of videos."""

    overrides = {}

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-safety-"))
        self.cfg = write_config(self.root, **self.overrides)
        self.lib = Library(self.cfg, resolver=None)
        self.client = FakeQbt()
        self.pipeline = Pipeline(self.cfg, self.lib, self.client)
        # Stop any back-off sleeps from actually sleeping.
        self.pipeline._stop.set()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    # These tests are about what happens when a file IS rewritten - the
    # verification, the deletion, the group rules.  A file whose audio already
    # plays is moved instead of rewritten and never reaches any of it, so the
    # fixtures here carry audio that has to be converted.  Tests about the
    # move path ask for AAC explicitly.
    default_acodec = "ac3"

    def make_torrent(self, name, files, progress=1.0):
        """files: list of (relative name, generate_video kwargs)."""
        content = self.cfg.download_root / name
        content.mkdir(parents=True, exist_ok=True)
        made = []
        for rel, kwargs in files:
            path = content / rel
            kwargs = dict(kwargs)
            kwargs.setdefault("acodec", self.default_acodec)
            generate_video(path, **kwargs)
            made.append(path)
        self.client.torrent_list.append(torrent(name, content, progress=progress))
        return content, made

    def drain(self, limit=20):
        """Process every pending file, then review the groups."""
        for _ in range(limit):
            job = self.pipeline._next_pending()
            if not job:
                break
            self.pipeline._process_file(*job)
        self.pipeline._review_groups()

    def group(self):
        snapshot = self.pipeline.state.snapshot()["groups"]
        self.assertEqual(len(snapshot), 1, f"expected one group, got {list(snapshot)}")
        return next(iter(snapshot.values()))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestHappyPath(PipelineCase):
    overrides = {"processing": {"dry_run": "false"}}

    def test_all_verified_then_torrent_removed_once(self):
        content, made = self.make_torrent("The.Bear.S03.1080p.WEB-DL-NTb", [
            ("The.Bear.S03E01.1080p.WEB-DL.mkv", {"seconds": 2}),
            ("The.Bear.S03E02.1080p.WEB-DL.mkv", {"seconds": 2}),
        ])
        self.pipeline._discover()
        self.drain()

        group = self.group()
        self.assertEqual(group["state"], GROUP_CLEANED)
        for entry in group["files"].values():
            self.assertEqual(entry["status"], FILE_DONE)
            self.assertTrue(Path(entry["output"]).is_file())

        self.assertEqual(len(self.client.deleted), 1)
        torrent_hash, delete_files = self.client.deleted[0]
        self.assertTrue(delete_files, "originals must be removed with the torrent")
        self.assertEqual(torrent_hash, self.client.torrent_list[0]["hash"])

    def test_outputs_land_in_the_library_with_sane_names(self):
        self.make_torrent("The.Bear.S03.1080p.WEB-DL-NTb", [
            ("The.Bear.S03E01.1080p.WEB-DL.mkv", {"seconds": 2}),
        ])
        self.pipeline._discover()
        self.drain()
        outputs = settled_videos(self.cfg.library_root)
        self.assertEqual(len(outputs), 1)
        self.assertIn("S03E01", outputs[0].name)
        self.assertIn("The Bear", str(outputs[0]))

    def test_second_review_does_not_delete_again(self):
        self.make_torrent("Pack", [("Show.S01E01.mkv", {"seconds": 2})])
        self.pipeline._discover()
        self.drain()
        self.assertEqual(len(self.client.deleted), 1)
        self.pipeline._review_groups()
        self.pipeline._review_groups()
        self.assertEqual(len(self.client.deleted), 1, "cleanup must not repeat")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestDryRun(PipelineCase):
    overrides = {"processing": {"dry_run": "true"}}

    def test_nothing_is_deleted_and_originals_survive(self):
        content, made = self.make_torrent("Pack", [
            ("Show.S01E01.mkv", {"seconds": 2}),
            ("Show.S01E02.mkv", {"seconds": 2}),
        ])
        self.pipeline._discover()
        self.drain()

        self.assertEqual(self.client.deleted, [], "dry run must never call delete")
        for path in made:
            self.assertTrue(path.is_file(), f"{path.name} was removed during a dry run")
        group = self.group()
        self.assertEqual(group["state"], GROUP_RETAINED)
        self.assertEqual(group["note"], "dry run")

    def test_dry_run_still_produces_outputs(self):
        self.make_torrent("Pack", [("Show.S01E01.mkv", {"seconds": 2})])
        self.pipeline._discover()
        self.drain()
        self.assertEqual(len(settled_videos(self.cfg.library_root)), 1)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestFailureIsolation(PipelineCase):
    overrides = {"processing": {"dry_run": "false"}}

    def test_one_unreadable_file_blocks_the_whole_group(self):
        content, made = self.make_torrent("Pack", [
            ("Show.S01E01.mkv", {"seconds": 2}),
        ])
        # A file that looks like a video and is not one.
        broken = content / "Show.S01E02.mkv"
        broken.write_bytes(b"this is not a video" * 500)

        self.pipeline._discover()
        self.drain()

        self.assertEqual(self.client.deleted, [], "a failure must stop all deletion")
        for path in made + [broken]:
            self.assertTrue(path.is_file())
        group = self.group()
        self.assertEqual(group["state"], GROUP_RETAINED)
        statuses = sorted(e["status"] for e in group["files"].values())
        self.assertEqual(statuses, [FILE_DONE, FILE_FAILED])

    def test_failed_verification_blocks_deletion(self):
        self.make_torrent("Pack", [
            ("Show.S01E01.mkv", {"seconds": 2}),
            ("Show.S01E02.mkv", {"seconds": 2}),
        ])
        original = media.verify_output
        calls = {"n": 0}

        def flaky(src_info, dst_path, cfg, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                return False, "simulated duration drift"
            return original(src_info, dst_path, cfg, **kwargs)

        media.verify_output = flaky
        try:
            self.pipeline._discover()
            self.drain()
        finally:
            media.verify_output = original

        self.assertEqual(self.client.deleted, [])
        self.assertEqual(self.group()["state"], GROUP_RETAINED)

    def test_missing_output_at_cleanup_time_blocks_deletion(self):
        self.make_torrent("Pack", [("Show.S01E01.mkv", {"seconds": 2})])
        self.pipeline._discover()
        job = self.pipeline._next_pending()
        self.pipeline._process_file(*job)

        # Something else removed the output between verify and cleanup.
        for output in settled_videos(self.cfg.library_root):
            output.unlink()

        self.pipeline._review_groups()
        self.assertEqual(self.client.deleted, [])
        group = self.group()
        self.assertEqual(group["state"], GROUP_RETAINED)
        self.assertEqual(group["note"], "outputs missing at cleanup")

    def test_qbt_delete_failure_keeps_everything(self):
        content, made = self.make_torrent("Pack", [("Show.S01E01.mkv", {"seconds": 2})])

        from stream_server.qbt import QbtError

        def refuse(torrent_hash, delete_files=True):
            raise QbtError("simulated API failure")

        self.client.delete = refuse
        self.pipeline._discover()
        self.drain()

        for path in made:
            self.assertTrue(path.is_file())
        self.assertEqual(self.group()["state"], GROUP_RETAINED)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestIncompleteFiles(PipelineCase):
    def test_incomplete_torrent_is_never_queued(self):
        self.make_torrent("Downloading", [("Show.S01E01.mkv", {"seconds": 2})],
                          progress=0.5)
        self.pipeline._discover()
        snapshot = self.pipeline.state.snapshot()["groups"]
        self.assertEqual(snapshot, {}, "an incomplete torrent must not be queued")
        self.assertIsNone(self.pipeline._next_pending())

    def test_file_still_being_written_is_skipped(self):
        self.cfg.quiet_seconds = 3600          # pretend every file is fresh
        content, made = self.make_torrent("Pack", [("Show.S01E01.mkv", {"seconds": 2})])
        self.pipeline._discover()
        job = self.pipeline._next_pending()
        self.assertIsNotNone(job)
        self.pipeline._process_file(*job)
        entry = self.group()["files"][str(made[0])]
        self.assertEqual(entry["status"], FILE_PENDING,
                         "a file that is still settling must stay pending")
        self.assertEqual(settled_videos(self.cfg.library_root), [])

    def test_qbittorrent_part_files_are_ignored(self):
        content = self.cfg.download_root / "Pack"
        content.mkdir(parents=True)
        (content / "Show.S01E01.mkv.!qB").write_bytes(b"x" * 1000)
        self.client.torrent_list.append(torrent("Pack", content, progress=1.0))
        self.pipeline._discover()
        self.assertEqual(self.pipeline.state.snapshot()["groups"], {})


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestDiskSpace(PipelineCase):
    overrides = {"processing": {"dry_run": "false", "min_free_bytes": "1000000000000"}}

    def test_low_disk_leaves_the_file_pending_and_deletes_nothing(self):
        content, made = self.make_torrent("Pack", [("Show.S01E01.mkv", {"seconds": 2})])
        self.pipeline._discover()
        self.drain()

        entry = self.group()["files"][str(made[0])]
        self.assertEqual(entry["status"], FILE_PENDING)
        self.assertIn("not enough space", entry["reason"])
        self.assertEqual(self.client.deleted, [])
        self.assertTrue(made[0].is_file())
        self.assertEqual(settled_videos(self.cfg.library_root), [])

    def test_space_check_arithmetic(self):
        class Cfg:
            size_headroom = 1.15
            min_free_bytes = 500
        original = media.free_bytes
        media.free_bytes = lambda path: 2000
        try:
            ok, available, required = media.have_space_for(1000, "/tmp", Cfg())
            self.assertEqual(required, 1650)
            self.assertTrue(ok)
            ok, _a, _r = media.have_space_for(2000, "/tmp", Cfg())
            self.assertFalse(ok)
        finally:
            media.free_bytes = original


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestFlaggedCodecs(PipelineCase):
    """A flagged codec is rewritten, labelled, and cleaned up like anything
    else.  The list is named here rather than taken from the defaults: this
    is about what flagging does, not about which codecs are on the list, and
    HEVC came off it once Chromium started playing it."""

    overrides = {"processing": {"dry_run": "false",
                                "flag_codecs": "hevc, av1, vc1"}}

    def test_a_flagged_codec_is_rewritten_labelled_and_still_cleaned_up(self):
        content, made = self.make_torrent("HEVC.Pack", [
            ("Show.S01E01.1080p.HEVC.mkv", {"seconds": 2, "vcodec": "libx265"}),
        ])
        self.pipeline._discover()
        self.drain()

        group = self.group()
        entry = group["files"][str(made[0])]
        self.assertEqual(entry["status"], FILE_FLAGGED)
        self.assertEqual(group["state"], GROUP_CLEANED)
        self.assertEqual(len(self.client.deleted), 1,
                         "HEVC no longer blocks cleanup")

        output = Path(entry["output"])
        self.assertTrue(output.is_file())
        record = self.lib.get(entry["out_vid"])
        self.assertEqual(record["status"], STATUS_MAY_NOT_PLAY)
        self.assertEqual(record["vcodec"], "hevc")

    def test_hevc_output_is_tagged_hvc1_not_hev1(self):
        content, made = self.make_torrent("HEVC.Pack", [
            ("Show.S01E01.HEVC.mkv", {"seconds": 2, "vcodec": "libx265"}),
        ])
        self.pipeline._discover()
        self.drain()
        output = settled_videos(self.cfg.library_root)[0]
        proc = media.run([
            self.cfg.ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_tag_string", "-of", "csv=p=0",
            str(output),
        ])
        tag = proc.stdout.decode().strip()
        self.assertEqual(tag, "hvc1",
                         "hev1 is refused by players that can decode HEVC fine")

    def test_hevc_is_not_flagged_by_default(self):
        """Chromium has played HEVC in <video> since M107 wherever the
        platform decodes it, and the Fire TV this runs on decodes it in
        hardware.  Labelling it "may not play" was telling people their
        working file was broken."""
        plain = write_config(Path(tempfile.mkdtemp(prefix="ss-flags-")))
        self.addCleanup(shutil.rmtree, plain.state_dir.parent, True)
        self.assertNotIn("hevc", plain.flag_codecs)
        self.assertNotIn("vp9", plain.flag_codecs)
        # Still flagged: these really do not decode anywhere that matters.
        self.assertIn("mpeg4", plain.flag_codecs)
        self.assertIn("wmv3", plain.flag_codecs)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestOrphans(PipelineCase):
    overrides = {"processing": {"dry_run": "false", "delete_orphans": "false"}}

    def test_orphan_is_processed_but_the_original_is_kept(self):
        path = self.cfg.download_root / "Loose.Movie.2021.1080p.WEBRip.mkv"
        generate_video(path, seconds=2, acodec=self.default_acodec)
        self.pipeline._discover()
        self.drain()

        self.assertTrue(path.is_file(), "an orphan must not be deleted by default")
        self.assertEqual(self.client.deleted, [])
        group = self.group()
        self.assertEqual(group["state"], GROUP_RETAINED)
        self.assertEqual(group["note"], "orphan retention")
        self.assertEqual(len(settled_videos(self.cfg.library_root)), 1)

    def test_file_owned_by_an_incomplete_torrent_is_not_an_orphan(self):
        content = self.cfg.download_root / "Busy"
        content.mkdir(parents=True)
        generate_video(content / "Show.S01E01.mkv", seconds=2, acodec=self.default_acodec)
        self.client.torrent_list.append(torrent("Busy", content, progress=0.4))
        self.pipeline._discover()
        self.assertEqual(self.pipeline.state.snapshot()["groups"], {})


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestOrphanDeletionEnabled(PipelineCase):
    overrides = {"processing": {"dry_run": "false", "delete_orphans": "true"}}

    def test_orphan_is_deleted_when_explicitly_enabled(self):
        path = self.cfg.download_root / "Loose.Movie.2021.1080p.WEBRip.mkv"
        generate_video(path, seconds=2, acodec=self.default_acodec)
        self.pipeline._discover()
        self.drain()

        self.assertFalse(path.exists(), "delete_orphans was on; original should be gone")
        self.assertEqual(self.group()["state"], GROUP_CLEANED)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestSubtitlesBeforeDeletion(PipelineCase):
    overrides = {"processing": {"dry_run": "false"}}

    def test_sidecar_subtitles_are_saved_before_cleanup(self):
        from .fixtures import write_srt
        content, made = self.make_torrent("Pack", [("Show.S01E01.mkv", {"seconds": 2})])
        write_srt(content / "Show.S01E01.en.srt")

        self.pipeline._discover()
        self.drain()

        vtts = list(self.cfg.subtitle_dir.glob("*.vtt"))
        self.assertTrue(vtts, "subtitles must be saved before originals are removed")
        text = vtts[0].read_text(encoding="utf-8")
        self.assertTrue(text.startswith("WEBVTT"))
        self.assertIn("00:00:01.000 --> 00:00:01.900", text)
        self.assertEqual(len(self.client.deleted), 1)


class TestVariantSafety(PipelineCase):
    def test_remove_variant_refuses_paths_outside_the_variant_dir(self):
        victim = self.cfg.library_root / "precious.mp4"
        victim.write_bytes(b"keep me")
        self.pipeline._remove_variant(str(victim))
        self.assertTrue(victim.is_file(), "only files under .variants may be pruned")

        outside = self.root / "outside.mp4"
        outside.write_bytes(b"keep me too")
        self.pipeline._remove_variant(str(outside))
        self.assertTrue(outside.is_file())

    def test_remove_variant_deletes_inside_the_variant_dir(self):
        self.cfg.variant_dir.mkdir(parents=True, exist_ok=True)
        variant = self.cfg.variant_dir / "abc123.+500ms.mp4"
        variant.write_bytes(b"shifted")
        self.pipeline._remove_variant(str(variant))
        self.assertFalse(variant.exists())


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestNoDuplicateListings(PipelineCase):
    """In dry-run mode the original always survives, so the index must not
    list the same episode twice."""

    overrides = {"processing": {"dry_run": "true"}}

    def test_processed_copy_supersedes_the_original(self):
        content, made = self.make_torrent("The.Bear.S03.1080p.WEB-DL-NTb", [
            ("The.Bear.S03E01.1080p.WEB-DL.mkv", {"seconds": 2}),
            ("The.Bear.S03E02.1080p.WEB-DL.mkv", {"seconds": 2}),
        ])
        self.pipeline._discover()
        self.drain()
        self.lib.scan(resolve_online=False)

        for path in made:
            self.assertTrue(path.is_file(), "dry run keeps the originals")

        tree = self.lib.tree()
        self.assertEqual(tree["counts"]["series"], 1)
        series = tree["series"][0]
        self.assertEqual(series["episode_count"], 2,
                         "each episode must be listed exactly once")
        episodes = [e for season in series["seasons"] for e in season["episodes"]]
        self.assertEqual(sorted(e["episode"] for e in episodes), [1, 2])
        for episode in episodes:
            self.assertEqual(episode["status"], STATUS_READY,
                             "the library copy should win over the original")

    def test_unprocessed_source_is_still_listed(self):
        """A file waiting to be processed must remain visible and playable."""
        path = self.cfg.download_root / "Waiting.S01E01.1080p.WEB-DL.mkv"
        generate_video(path, seconds=2, acodec=self.default_acodec)
        self.lib.scan(resolve_online=False)
        tree = self.lib.tree()
        self.assertEqual(tree["counts"]["series"], 1)
        episode = tree["series"][0]["seasons"][0]["episodes"][0]
        self.assertEqual(episode["status"], "source")
        self.assertIsNotNone(self.lib.path_for(episode["vid"]))


class TestNameSanitising(unittest.TestCase):
    def test_path_separators_are_stripped(self):
        self.assertNotIn("/", safe_component("Some/Show: Part 2"))
        self.assertNotIn("\\", safe_component("Back\\slash"))

    def test_traversal_text_cannot_become_a_component(self):
        result = safe_component("../../etc/passwd")
        self.assertNotIn("/", result)
        self.assertFalse(result.startswith("."))

    def test_control_characters_removed(self):
        self.assertEqual(safe_component("Bad\x00Name\x1f"), "Bad Name")

    def test_empty_falls_back(self):
        self.assertEqual(safe_component("   ..  "), "untitled")
        self.assertEqual(safe_component(""), "untitled")

    def test_length_is_capped(self):
        self.assertLessEqual(len(safe_component("x" * 500)), 120)


if __name__ == "__main__":
    unittest.main()


class TestStaleProcessing(unittest.TestCase):
    """A restart mid-remux must not strand a title on "processing" forever.

    Nothing downstream can recover from it: _derive_metadata will not
    recompute a processing record, scan() will not drop one, and tree()
    reports the whole title as processing if any episode is. Before the
    reconciliation at startup, one interrupted remux meant a series that
    claimed to be working on something for the rest of time.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-stale-"))
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _record(self, vid, root, vcodec, status=STATUS_PROCESSING):
        self.lib.put(vid, {
            "root": root,
            "path": str(self.cfg.library_root / f"{vid}.mp4"),
            "rel": f"{vid}.mp4",
            "filename": f"{vid}.mp4",
            "kind": "series",
            "title": "Show",
            "series_title": "Show",
            "season": 1,
            "episode": 1,
            "vcodec": vcodec,
            "status": status,
            "error": "half-written",
        })

    def test_playable_library_file_becomes_ready(self):
        self._record("a" * 12, "library", "h264")
        self.assertEqual(self.lib.clear_stale_processing(), ["aaaaaaaaaaaa.mp4"])
        record = self.lib.get("a" * 12)
        self.assertEqual(record["status"], STATUS_READY)
        self.assertFalse(record["flagged_codec"])
        # The stale error text must go too, or the UI keeps showing it.
        self.assertNotIn("error", record)

    def test_flagged_library_file_becomes_may_not_play(self):
        self._record("b" * 12, "library", "mpeg4")
        self.lib.clear_stale_processing()
        record = self.lib.get("b" * 12)
        self.assertEqual(record["status"], STATUS_MAY_NOT_PLAY)
        self.assertTrue(record["flagged_codec"])

    def test_unprocessed_source_goes_back_to_source(self):
        self._record("c" * 12, "downloads", "h264")
        self.lib.clear_stale_processing()
        self.assertEqual(self.lib.get("c" * 12)["status"], STATUS_SOURCE)

    def test_settled_records_are_untouched(self):
        self._record("d" * 12, "library", "h264", status=STATUS_READY)
        self.assertEqual(self.lib.clear_stale_processing(), [])
        self.assertEqual(self.lib.get("d" * 12)["status"], STATUS_READY)

    def test_title_stops_reporting_processing(self):
        self._record("e" * 12, "library", "h264")
        series = self.lib.tree()["series"]
        self.assertEqual([s["status"] for s in series], [STATUS_PROCESSING])
        self.lib.clear_stale_processing()
        series = self.lib.tree()["series"]
        self.assertEqual([s["status"] for s in series], [STATUS_READY])

    def test_pipeline_reconciles_on_construction(self):
        self._record("f" * 12, "library", "h264")
        Pipeline(self.cfg, self.lib, FakeQbt())
        self.assertEqual(self.lib.get("f" * 12)["status"], STATUS_READY)


class TestReconsideringRetainedGroups(unittest.TestCase):
    """Reviewing is one-shot, which is wrong when the reason was a setting.

    A group retained because dry run was on must be looked at again once dry
    run is off, or turning it off leaves every already-converted original on
    disk forever with no way back but deleting jobs.json by hand. A group
    retained because something actually failed must stay retained.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-reopen-"))
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)
        self.pipeline = Pipeline(self.cfg, self.lib, FakeQbt())
        self.pipeline._stop.set()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _group(self, group_id, note):
        with self.pipeline.state.mutate() as data:
            data["groups"][group_id] = {
                "id": group_id, "kind": "orphan", "name": group_id,
                "hash": None, "files": {}, "state": GROUP_RETAINED, "note": note,
            }

    def _state(self, group_id):
        return self.pipeline.state.snapshot()["groups"][group_id]["state"]

    def test_a_dry_run_group_reopens_once_dry_run_is_off(self):
        self._group("g1", "dry run")
        self.cfg.dry_run = False
        self.assertEqual(self.pipeline._reconsider_retained(), 1)
        self.assertEqual(self._state("g1"), GROUP_ACTIVE)

    def test_it_stays_retained_while_dry_run_is_still_on(self):
        self._group("g1", "dry run")
        self.cfg.dry_run = True
        self.assertEqual(self.pipeline._reconsider_retained(), 0)
        self.assertEqual(self._state("g1"), GROUP_RETAINED)

    def test_an_orphan_group_reopens_once_orphan_deletion_is_on(self):
        self._group("g2", "orphan retention")
        self.cfg.dry_run = False
        self.cfg.delete_orphans = True
        self.pipeline._reconsider_retained()
        self.assertEqual(self._state("g2"), GROUP_ACTIVE)

    def test_a_failure_is_a_fact_about_the_files_and_stays_retained(self):
        self._group("g3", "1 file(s) failed")
        self._group("g4", "outputs missing at cleanup")
        self._group("g5", "output among originals")
        self.cfg.dry_run = False
        self.cfg.delete_orphans = True
        self.assertEqual(self.pipeline._reconsider_retained(), 0)
        for group_id in ("g3", "g4", "g5"):
            self.assertEqual(self._state(group_id), GROUP_RETAINED, group_id)

    def test_a_cleaned_group_is_never_reopened(self):
        with self.pipeline.state.mutate() as data:
            data["groups"]["g6"] = {
                "id": "g6", "kind": "orphan", "name": "g6", "hash": None,
                "files": {}, "state": GROUP_CLEANED, "note": "dry run",
            }
        self.cfg.dry_run = False
        self.pipeline._reconsider_retained()
        self.assertEqual(self._state("g6"), GROUP_CLEANED)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestOutputThatMoved(PipelineCase):
    """A converted file that has been relocated is still a converted file.

    Changing library_root moves the outputs, which leaves the path recorded
    against the group pointing at where the file used to be. Taking that at
    face value would mean keeping originals that are in fact safely converted,
    which is the duplication the move was meant to end.
    """

    overrides = {"processing": {"dry_run": "true"}}

    def test_review_follows_the_output_to_its_new_home(self):
        content, made = self.make_torrent("Show.S01", [
            ("Show.S01E01.mkv", {"seconds": 1}),
        ])
        self.pipeline._discover()
        self.drain()
        group = self.group()
        entry = next(iter(group["files"].values()))
        original_output = Path(entry["output"])
        self.assertTrue(original_output.is_file())

        # Move it the way a library_root migration would, and reindex.
        moved_root = self.root / "moved"
        moved_root.mkdir()
        relative = original_output.relative_to(self.cfg.library_root)
        destination = moved_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(original_output), str(destination))
        self.cfg.library_root = moved_root
        self.lib._roots["library"] = moved_root
        self.lib.scan(resolve_online=False)

        # Dry run off, so the group is re-opened and reviewed again.
        self.cfg.dry_run = False
        self.pipeline._reconsider_retained()
        self.pipeline._review_groups()

        reviewed = self.group()
        self.assertEqual(reviewed["state"], GROUP_CLEANED, reviewed.get("note"))
        # A torrent group is cleaned through the API, which takes the data with
        # it; the fake client records the call rather than unlinking.
        self.assertEqual(len(self.client.deleted), 1, "the torrent was kept")
        self.assertTrue(destination.is_file(), "the converted file was deleted")
        self.assertEqual(
            os.path.realpath(reviewed["files"][str(made[0])]["output"]),
            os.path.realpath(destination),
            "the moved output was not recorded")

    def test_an_output_that_is_really_gone_still_keeps_the_originals(self):
        content, made = self.make_torrent("Show.S02", [
            ("Show.S02E01.mkv", {"seconds": 1}),
        ])
        self.pipeline._discover()
        self.drain()
        entry = next(iter(self.group()["files"].values()))
        Path(entry["output"]).unlink()
        self.lib.scan(resolve_online=False)

        self.cfg.dry_run = False
        self.pipeline._reconsider_retained()
        self.pipeline._review_groups()

        reviewed = self.group()
        self.assertEqual(reviewed["state"], GROUP_RETAINED)
        self.assertEqual(reviewed["note"], "outputs missing at cleanup")
        self.assertTrue(made[0].exists(), "deleted an original with no output")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestOriginalDeletedByHand(PipelineCase):
    """A file someone already removed is the job done, not a failure.

    Deleting originals by hand before the server gets to them produced an
    ERROR per file and a report of "deleted 0 original(s)", which reads like
    something went wrong when the intended outcome had simply been reached
    another way.

    These use orphan groups, not torrents: a torrent is cleaned by asking
    qBittorrent to remove it with its data, so it never unlinks anything
    itself. An orphan - a file whose torrent is already gone - is the case
    that reaches the unlink, and the case this actually happened in.
    """

    overrides = {"processing": {"dry_run": "false", "delete_orphans": "true"}}

    def _orphan(self, name):
        path = self.cfg.download_root / name
        generate_video(path, seconds=1, acodec=self.default_acodec)
        self.pipeline._discover()
        for _ in range(5):
            job = self.pipeline._next_pending()
            if not job:
                break
            self.pipeline._process_file(*job)
        return path

    def test_an_already_gone_original_is_not_logged_as_an_error(self):
        path = self._orphan("Gone.S01E01.mkv")
        path.unlink()             # the user got there first
        with self.assertNoLogs("pipeline", level="ERROR"):
            self.pipeline._review_groups()
        self.assertEqual(self.group()["state"], GROUP_CLEANED)

    def test_it_is_reported_as_already_gone_rather_than_deleted(self):
        path = self._orphan("Gone.S01E02.mkv")
        path.unlink()
        with self.assertLogs("pipeline", level="WARNING") as caught:
            self.pipeline._review_groups()
        self.assertTrue(any("already gone" in line for line in caught.output),
                        caught.output)

    def test_a_normal_original_is_still_deleted(self):
        path = self._orphan("Here.S01E01.mkv")
        self.pipeline._review_groups()
        self.assertFalse(path.exists())
        self.assertEqual(self.group()["state"], GROUP_CLEANED)

    def test_a_file_that_cannot_be_deleted_is_still_an_error(self):
        path = self._orphan("Stuck.S01E01.mkv")
        # A directory in its place: unlink fails with something that is not
        # "already gone", which must stay loud.
        path.unlink()
        path.mkdir()
        with self.assertLogs("pipeline", level="ERROR"):
            self.pipeline._review_groups()


class TestWorkIsNotRepeated(PipelineCase):
    """A converted file must not be converted again under a new group id.

    This is the bug that hit the real library.  A torrent group finishes,
    the pipeline removes the torrent from qBittorrent - and from that moment
    the very same source files belong to no torrent at all.  Discovery sees
    them as orphans and registers each one under a fresh ``orphan:`` group
    with no memory of the work already done, so every episode gets remuxed a
    second time.  "Already converted" has to be recorded against the path,
    because the group id is exactly what changes.
    """

    overrides = {"processing": {"dry_run": "true", "delete_orphans": "true"}}

    def _run_everything(self):
        self.pipeline._discover()
        done = []
        for _ in range(20):
            job = self.pipeline._next_pending()
            if not job:
                break
            self.pipeline._process_file(*job)
            done.append(job[1])
        return done

    def test_a_file_from_a_vanished_torrent_is_not_redone(self):
        content, made = self.make_torrent("Show.S01.WEB-DL", [
            ("Show.S01E01.WEB-DL.mkv", {"seconds": 1}),
        ])
        first = self._run_everything()
        self.assertEqual(len(first), 1)

        # The torrent is gone; the file stays. It is now an orphan.
        self.client.torrent_list.clear()
        self.pipeline._discover()

        self.assertIsNone(self.pipeline._next_pending(),
                          "the file was queued for conversion a second time")

    def test_the_new_group_records_it_as_already_converted(self):
        self.make_torrent("Show.S01.WEB-DL", [
            ("Show.S01E02.WEB-DL.mkv", {"seconds": 1}),
        ])
        self._run_everything()
        self.client.torrent_list.clear()
        self.pipeline._discover()

        entries = []
        with self.pipeline.state.mutate() as data:
            for gid, group in data["groups"].items():
                if gid.startswith("orphan:"):
                    entries.extend(group["files"].values())
        self.assertTrue(entries, "no orphan group was registered")
        for entry in entries:
            self.assertEqual(entry["status"], "done")
            self.assertEqual(entry.get("reason"), "already converted")

    def test_a_replaced_source_is_converted_again(self):
        """Same path, different file: that is new work, not a repeat."""
        content, made = self.make_torrent("Show.S01.WEB-DL", [
            ("Show.S01E03.WEB-DL.mkv", {"seconds": 1}),
        ])
        self._run_everything()
        self.client.torrent_list.clear()

        # Re-download: same name, different content.
        generate_video(made[0], seconds=2, acodec=self.default_acodec)
        self.pipeline._discover()
        self.assertIsNotNone(self.pipeline._next_pending(),
                             "a re-downloaded file must be converted again")

    def test_a_group_settled_without_conversion_is_still_reviewed(self):
        """All files already done means no conversion to hang the review off.

        Review used to run only after a file was converted, so a group whose
        every file was settled at registration stayed active for good and its
        redundant originals were never reclaimed.
        """
        content, made = self.make_torrent("Show.S01.WEB-DL", [
            ("Show.S01E05.WEB-DL.mkv", {"seconds": 1}),
        ])
        self._run_everything()
        self.client.torrent_list.clear()

        self.pipeline.last_poll = float("-inf")
        self.pipeline._tick()

        with self.pipeline.state.mutate() as data:
            states = [g.get("state") for gid, g in data["groups"].items()
                      if gid.startswith("orphan:")]
        self.assertTrue(states, "no orphan group was registered")
        self.assertNotIn("active", states,
                         "the group was never reviewed, so its original stays")

    def test_a_deleted_output_means_the_work_is_not_done(self):
        self.make_torrent("Show.S01.WEB-DL", [
            ("Show.S01E04.WEB-DL.mkv", {"seconds": 1}),
        ])
        self._run_everything()
        with self.pipeline.state.mutate() as data:
            outputs = [e["output"] for g in data["groups"].values()
                       for e in g["files"].values() if e.get("output")]
        self.assertTrue(outputs)
        for out in outputs:
            Path(out).unlink()

        self.client.torrent_list.clear()
        self.pipeline._discover()
        self.assertIsNotNone(self.pipeline._next_pending(),
                             "the output is gone, so it has to be remade")


class TestAbandonedTempFiles(PipelineCase):
    """A remux killed mid-write leaves a .part file nothing ever reclaims.

    Two of them were sitting in the real library, 307 MiB between them - one
    from a conversion that failed months of episodes ago, one from a restart.
    Every interrupted remux leaks roughly an episode's worth of disk.
    """

    def test_stale_part_files_are_removed_at_startup(self):
        season = self.cfg.library_root / "Show" / "Season 01"
        season.mkdir(parents=True, exist_ok=True)
        stale = season / ".Show - S01E01.mp4.part"
        stale.write_bytes(b"x" * 4096)

        self.pipeline._sweep_part_files()

        self.assertFalse(stale.exists(), "the abandoned temp file was kept")

    def test_real_outputs_are_left_alone(self):
        season = self.cfg.library_root / "Show" / "Season 01"
        season.mkdir(parents=True, exist_ok=True)
        keep = season / "Show - S01E02.mp4"
        keep.write_bytes(b"x" * 4096)
        # A visible file that merely ends in .part is not ours.
        odd = season / "notes.part"
        odd.write_bytes(b"x" * 16)

        self.pipeline._sweep_part_files()

        self.assertTrue(keep.exists(), "a finished output was deleted")
        self.assertTrue(odd.exists(), "an unrelated file was deleted")

    def test_it_survives_a_missing_library_root(self):
        import shutil
        shutil.rmtree(self.cfg.library_root, ignore_errors=True)
        self.pipeline._sweep_part_files()        # must not raise


class TestOlderCopyIsRetired(PipelineCase):
    """A second rip of an episode replaces the first instead of joining it.

    Output names carry the episode title when the source filename gave one,
    so the same episode from two rips lands on two different paths and both
    survive.  That is how Season 2 ended up with an XviD copy named
    "- S02E01.mp4" beside a WEB-DL copy named "- S02E01 - Charlie Gets
    Crippled.mp4", each about 250 MB, with only one of them reachable.
    """

    overrides = {"processing": {"dry_run": "false", "delete_orphans": "true"}}

    def _process(self, name):
        path = self.cfg.download_root / name
        generate_video(path, seconds=1, acodec=self.default_acodec)
        self.pipeline._discover()
        for _ in range(5):
            job = self.pipeline._next_pending()
            if not job:
                break
            self.pipeline._process_file(*job)
        return path

    def _outputs(self):
        return sorted(p.name for p in settled_videos(self.cfg.library_root))

    def test_the_second_rip_replaces_the_first(self):
        self._process("Show.S01E01.DVDRip.mkv")
        first = self._outputs()
        self.assertEqual(len(first), 1, first)

        self._process("Show.S01E01.Pilot.1080p.WEB-DL.mkv")
        after = self._outputs()

        self.assertEqual(len(after), 1,
                         "both copies of the episode are on disk: %s" % after)

    def test_the_better_name_is_the_one_kept(self):
        self._process("Show.S01E01.DVDRip.mkv")
        self._process("Show.S01E01.Pilot.1080p.WEB-DL.mkv")
        kept = self._outputs()
        self.assertEqual(len(kept), 1, kept)
        self.assertIn("Pilot", kept[0],
                      "the copy with the episode title should be the survivor")

    def test_a_different_episode_is_not_retired(self):
        self._process("Show.S01E01.DVDRip.mkv")
        self._process("Show.S01E02.DVDRip.mkv")
        self.assertEqual(len(self._outputs()), 2,
                         "a different episode was treated as a duplicate")

    def test_the_replacements_own_source_is_spared(self):
        """Retiring the old copy must not reach the new copy's original.

        Whether that original is kept is the pipeline's decision - dry run,
        a torrent still seeding, a group retained after a failure.  Retiring
        a duplicate has no business overruling it.
        """
        self._process("Show.S01E01.DVDRip.mkv")
        new_source = self.cfg.download_root / "Show.S01E01.Pilot.1080p.WEB-DL.mkv"
        generate_video(new_source, seconds=1, acodec=self.default_acodec)
        self.pipeline._discover()
        job = self.pipeline._next_pending()
        self.pipeline._process_file(*job)

        # The group has not been reviewed yet, so this source is still the
        # pipeline's to keep or delete.
        self.assertTrue(new_source.exists(),
                        "the new copy's own original was deleted by the retire step")


class TestQueuedTwice(PipelineCase):
    """The same file can be queued in two groups at once.

    Remove a torrent from qBittorrent once it has downloaded - the normal
    thing to do - and its files belong to nobody, so discovery registers them
    again as orphans while the torrent group is still working through them.
    Registration consults the done map, but only for files it is adding; an
    entry already at pending is never looked at again, so the file gets
    converted a second time for nothing.  On a Pi Zero that is an hour of CPU
    per season, and it blocked on a full disk instead.
    """

    overrides = {"processing": {"dry_run": "false", "delete_orphans": "true"}}

    def test_a_file_converted_elsewhere_is_not_converted_again(self):
        content, made = self.make_torrent("Show.S01.WEB-DL", [
            ("Show.S01E01.WEB-DL.mkv", {"seconds": 1}),
        ])
        self.pipeline._discover()
        job = self.pipeline._next_pending()
        self.pipeline._process_file(*job)

        # A second group lays claim to the same file, as an orphan would.
        self.pipeline._register_group(
            group_id="orphan:duplicate", kind="orphan", name="dup",
            torrent_hash=None, files=[str(made[0])])
        with self.pipeline.state.mutate() as data:
            data["groups"]["orphan:duplicate"]["files"][str(made[0])] = {
                "status": "pending"}        # as it would be if queued first

        calls = []
        real = media.run
        def spy(command, **kwargs):
            calls.append(command)
            return real(command, **kwargs)
        media.run = spy
        try:
            self.pipeline._process_file("orphan:duplicate", str(made[0]))
        finally:
            media.run = real

        remux = [c for c in calls if any("-c:v" in str(part) for part in c)]
        self.assertEqual(remux, [], "the file was remuxed a second time")
        with self.pipeline.state.mutate() as data:
            entry = data["groups"]["orphan:duplicate"]["files"][str(made[0])]
        self.assertEqual(entry["status"], "done")
        self.assertEqual(entry.get("reason"), "already converted")


class TestVanishedTorrentCleanup(PipelineCase):
    """A torrent removed by hand cannot take its files with it.

    Cleanup asks qBittorrent to remove the torrent along with its data.  When
    the torrent is already gone that call does nothing, the group is marked
    cleaned, and the originals stay on disk - which is how Season 2's sources
    survived their own cleanup and came back as orphans.
    """

    overrides = {"processing": {"dry_run": "false", "delete_orphans": "true"}}

    def test_the_originals_are_deleted_anyway(self):
        content, made = self.make_torrent("Show.S01.WEB-DL", [
            ("Show.S01E01.WEB-DL.mkv", {"seconds": 1}),
        ])
        self.pipeline._discover()
        job = self.pipeline._next_pending()
        self.pipeline._process_file(*job)

        # Removed from qBittorrent before cleanup runs.
        self.client.torrent_list.clear()
        self.pipeline._review_groups()

        self.assertFalse(made[0].exists(),
                         "the original outlived its own cleanup")

    def test_a_live_torrent_still_goes_through_the_api(self):
        content, made = self.make_torrent("Show.S01.WEB-DL", [
            ("Show.S01E02.WEB-DL.mkv", {"seconds": 1}),
        ])
        self.pipeline._discover()
        job = self.pipeline._next_pending()
        self.pipeline._process_file(*job)
        self.pipeline._review_groups()

        self.assertTrue(self.client.deleted,
                        "a live torrent should be removed through the API")


class TestSpaceDoesNotBlockTheQueue(PipelineCase):
    """One file too big for the remaining space must not stop the rest.

    _next_pending returned the first pending file every time, so a file that
    could not fit was handed back on every pass and nothing behind it ever
    ran - including work that needed no space at all and would have freed
    some.  Three seasons filled the card this way: the first unconvertible
    episode held up six whose originals were waiting to be reclaimed.
    """

    overrides = {"processing": {"dry_run": "false", "delete_orphans": "true",
                                "min_free_bytes": str(1 << 62)}}

    def test_a_blocked_file_is_stood_down_and_the_queue_moves_on(self):
        first = self.cfg.download_root / "Show.S01E01.WEB-DL.mkv"
        second = self.cfg.download_root / "Show.S01E02.WEB-DL.mkv"
        generate_video(first, seconds=1, acodec=self.default_acodec)
        generate_video(second, seconds=1, acodec=self.default_acodec)
        self.pipeline._discover()

        job = self.pipeline._next_pending()
        self.assertIsNotNone(job)
        self.pipeline._process_file(*job)          # fails for want of space
        blocked = job[1]

        nxt = self.pipeline._next_pending()
        self.assertIsNotNone(nxt, "the queue stopped at the blocked file")
        self.assertNotEqual(nxt[1], blocked,
                            "the same unprocessable file was handed back")

    def test_it_is_still_pending_not_failed(self):
        path = self.cfg.download_root / "Show.S01E03.WEB-DL.mkv"
        generate_video(path, seconds=1, acodec=self.default_acodec)
        self.pipeline._discover()
        job = self.pipeline._next_pending()
        self.pipeline._process_file(*job)

        with self.pipeline.state.mutate() as data:
            entry = data["groups"][job[0]]["files"][job[1]]
        self.assertEqual(entry["status"], "pending",
                         "waiting for room is not a failure")
        self.assertGreater(entry.get("blocked_until") or 0, 0)


class TestVanishedButConverted(PipelineCase):
    """A source that is gone because it was converted is not a failure.

    The same file can sit in two groups - a torrent group and an orphan group
    registered after the torrent was removed.  Whichever runs first has its
    original cleaned up, and the other group then finds the file missing.
    Calling that a failure retires the whole group as broken and reports 15
    converted episodes as 3 failures.
    """

    overrides = {"processing": {"dry_run": "false", "delete_orphans": "true"}}

    def test_it_counts_as_done_not_failed(self):
        path = self.cfg.download_root / "Show.S01E01.WEB-DL.mkv"
        generate_video(path, seconds=1, acodec=self.default_acodec)
        self.pipeline._discover()
        job = self.pipeline._next_pending()
        self.pipeline._process_file(*job)

        # A second group holding the same file, whose original is now gone.
        self.pipeline._register_group(
            group_id="torrent:other", kind="torrent", name="other",
            torrent_hash="f" * 40, files=[str(path)])
        with self.pipeline.state.mutate() as data:
            data["groups"]["torrent:other"]["files"][str(path)] = {
                "status": "pending"}
        if path.exists():
            path.unlink()

        self.pipeline._process_file("torrent:other", str(path))

        with self.pipeline.state.mutate() as data:
            entry = data["groups"]["torrent:other"]["files"][str(path)]
        self.assertEqual(entry["status"], "done",
                         "converted work was reported as a failure")
        self.assertEqual(entry.get("reason"), "already converted")

    def test_a_genuinely_missing_file_still_fails(self):
        self.pipeline._register_group(
            group_id="orphan:ghost", kind="orphan", name="ghost",
            torrent_hash=None,
            files=[str(self.cfg.download_root / "never-existed.mkv")])
        path = str(self.cfg.download_root / "never-existed.mkv")
        self.pipeline._process_file("orphan:ghost", path)
        with self.pipeline.state.mutate() as data:
            entry = data["groups"]["orphan:ghost"]["files"][path]
        self.assertEqual(entry["status"], "failed")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestOnlyAudioForcesARewrite(PipelineCase):
    """The video stream is never re-encoded and browsers demux Matroska, so
    the container alone is no reason to write a new file.  Audio a browser
    cannot decode is the only reason left."""

    overrides = {"processing": {"dry_run": "false", "delete_orphans": "true"}}

    def test_playable_audio_means_the_file_is_moved_not_rewritten(self):
        _, made = self.make_torrent("Pack", [
            ("Show.S01E01.mkv", {"seconds": 1, "acodec": "aac"}),
        ])
        before = made[0].read_bytes()
        self.pipeline._discover()
        self.drain()

        outputs = settled_videos(self.cfg.library_root)
        self.assertEqual(len(outputs), 1, outputs)
        self.assertEqual(outputs[0].suffix, ".mkv",
                         "a file that plays was rewritten as MP4 anyway")
        self.assertEqual(outputs[0].read_bytes(), before,
                         "the bytes changed, so it was rebuilt not moved")
        self.assertFalse(made[0].exists(), "two copies are left on disk")

    def test_undecodable_audio_is_still_converted(self):
        _, made = self.make_torrent("Pack", [
            ("Show.S01E01.mkv", {"seconds": 1, "acodec": "ac3"}),
        ])
        self.pipeline._discover()
        self.drain()

        outputs = settled_videos(self.cfg.library_root)
        self.assertEqual(len(outputs), 1, outputs)
        self.assertEqual(outputs[0].suffix, ".mp4",
                         "audio a browser cannot decode was left alone")
        # A torrent's originals go when qBittorrent drops the torrent, so
        # what is checked here is the request, not the directory.
        self.assertEqual([flag for _, flag in self.client.deleted], [True],
                         "the originals were never asked to be removed")

    def test_a_mixed_torrent_settles_every_file_exactly_once(self):
        _, made = self.make_torrent("Pack", [
            ("Show.S01E01.mkv", {"seconds": 1, "acodec": "aac"}),
            ("Show.S01E02.mkv", {"seconds": 1, "acodec": "ac3"}),
        ])
        self.pipeline._discover()
        self.drain()

        outputs = settled_videos(self.cfg.library_root)
        self.assertEqual(len(outputs), 2, outputs)
        self.assertEqual(sorted(p.suffix for p in outputs), [".mkv", ".mp4"])
        # The moved one really is gone from the download folder; the rewritten
        # one goes with the torrent, which the group must still ask for - a
        # mixed group used to give up and keep everything.
        self.assertFalse(made[0].exists(), "the moved file left a duplicate")
        self.assertEqual([flag for _, flag in self.client.deleted], [True],
                         "a mixed group kept its originals")
        self.assertEqual(self.group()["state"], GROUP_CLEANED)

    def test_a_moved_file_does_not_wait_for_room_to_copy_itself(self):
        """The whole point.  A rewrite needs space for both copies at once,
        which is what stranded a film on a full disk; a rename needs none.
        """
        self.cfg.min_free_bytes = 1 << 62      # nothing would ever fit
        _, made = self.make_torrent("Pack", [
            ("Show.S01E01.mkv", {"seconds": 1, "acodec": "aac"}),
        ])
        self.pipeline._discover()
        self.drain()

        self.assertEqual(len(settled_videos(self.cfg.library_root)), 1,
                         "a move was held back by a disk-space check")
        self.assertIsNone(self.pipeline.last_error)

    def test_a_rewrite_still_waits_for_room(self):
        self.cfg.min_free_bytes = 1 << 62
        self.make_torrent("Pack", [
            ("Show.S01E01.mkv", {"seconds": 1, "acodec": "ac3"}),
        ])
        self.pipeline._discover()
        self.drain()

        self.assertEqual(settled_videos(self.cfg.library_root), [])
        self.assertIn("not enough space", self.pipeline.last_error or "")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestMovingDoesNotUnlockTheTorrent(PipelineCase):
    """A moved file has left the payload, so it neither needs deleting nor
    stops the torrent going.  The case where something IS still in the
    payload lives in test_single_root, where the layout allows it."""

    overrides = {"processing": {"dry_run": "false", "delete_orphans": "true"}}

    def test_a_torrent_whose_files_all_moved_is_still_removed(self):
        """Nothing of ours is in the payload any more, so leaving the torrent
        would strand it in qBittorrent pointing at files that have gone."""
        self.make_torrent("Pack", [
            ("Show.S01E01.mkv", {"seconds": 1, "acodec": "aac"}),
            ("Show.S01E02.mkv", {"seconds": 1, "acodec": "aac"}),
        ])
        self.pipeline._discover()
        self.drain()

        self.assertEqual([flag for _, flag in self.client.deleted], [True],
                         "the torrent was left behind")
        self.assertEqual(self.group()["state"], GROUP_CLEANED)
        self.assertEqual(len(settled_videos(self.cfg.library_root)), 2)
