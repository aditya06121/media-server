"""Deleting a title from the UI.

This is the second piece of destructive code in the project, and unlike the
pipeline's cleanup it runs the moment someone presses a button, so the checks
here are about blast radius: that it takes everything belonging to the title,
nothing belonging to anything else, and nothing outside the roots it is
allowed to touch.
"""

import http.client
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server.library import Library
from stream_server.parse import PARSE_GENERATION

from .fixtures import HAVE_FFMPEG, generate_video, write_config, write_srt


class DeleteCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-del-"))
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _title(self, vid="a" * 12, name="Show - S01E01.mp4", root="library",
               episode=1):
        """episode must match the name: two records claiming the same episode
        are two copies of one title, and deleting it takes both."""
        base = self.cfg.library_root if root == "library" else self.cfg.download_root
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 2048)
        self.lib.put(vid, {
            "root": root, "path": str(path), "rel": name, "filename": name,
            "kind": "series", "title": "Show", "series_title": "Show",
            "season": 1, "episode": episode, "status": "ready", "size": 2048,
        })
        return path


class TestDeleteOneTitle(DeleteCase):
    def test_the_file_and_the_record_both_go(self):
        path = self._title()
        removed, freed = self.lib.delete("a" * 12)
        self.assertFalse(path.exists())
        self.assertEqual(removed, [str(path)])
        self.assertEqual(freed, 2048)
        self.assertIsNone(self.lib.get("a" * 12))

    def test_the_superseded_source_goes_too(self):
        """Otherwise the source reappears as unprocessed and is converted
        all over again, which is the opposite of what delete means."""
        output = self._title("a" * 12)
        source = self.cfg.download_root / "torrent" / "Show.S01E01.mkv"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"y" * 4096)
        self.lib.put("b" * 12, {
            "root": "downloads", "path": str(source), "rel": "torrent/Show.S01E01.mkv",
            "filename": "Show.S01E01.mkv", "status": "source",
            "replaced_by": "a" * 12, "size": 4096,
        })
        self.assertCountEqual(self.lib.related_vids("a" * 12), ["a" * 12, "b" * 12])

        removed, freed = self.lib.delete("a" * 12)
        self.assertFalse(output.exists())
        self.assertFalse(source.exists(), "the original was left behind")
        self.assertEqual(freed, 2048 + 4096)
        self.assertIsNone(self.lib.get("b" * 12))

    def test_an_unrelated_title_is_untouched(self):
        keep = self._title("c" * 12, "Show - S01E02.mp4", episode=2)
        self._title("a" * 12)
        self.lib.delete("a" * 12)
        self.assertTrue(keep.exists())
        self.assertIsNotNone(self.lib.get("c" * 12))

    def test_the_variant_goes_with_it(self):
        self._title()
        variant = self.cfg.variant_dir / "aaaaaaaaaaaa.a1.+0ms.mp4"
        variant.parent.mkdir(parents=True, exist_ok=True)
        variant.write_bytes(b"v" * 512)
        self.lib.put("a" * 12, variant_path=str(variant), play_path=str(variant))
        removed, _ = self.lib.delete("a" * 12)
        self.assertFalse(variant.exists())
        self.assertIn(str(variant), removed)

    def test_subtitles_go_with_it(self):
        self._title()
        self.cfg.subtitle_dir.mkdir(parents=True, exist_ok=True)
        track = self.cfg.subtitle_dir / "aaaaaaaaaaaa.dl1.vtt"
        track.write_text("WEBVTT\n\n", encoding="utf-8")
        other = self.cfg.subtitle_dir / "somebodyelse.dl1.vtt"
        other.write_text("WEBVTT\n\n", encoding="utf-8")
        self.lib.put("a" * 12, subtitles=[
            {"id": "dl1", "label": "EN", "file": "aaaaaaaaaaaa.dl1.vtt"},
        ])
        self.lib.delete("a" * 12)
        self.assertFalse(track.exists())
        self.assertTrue(other.exists(), "another title's subtitle was deleted")

    def test_deleting_something_unknown_does_nothing(self):
        self.assertEqual(self.lib.delete("f" * 12), ([], 0))
        self.assertEqual(self.lib.related_vids("f" * 12), [])


class TestDeleteStaysInBounds(DeleteCase):
    """The index is a file on disk; it is not treated as trustworthy input."""

    def test_a_path_outside_the_media_roots_is_refused(self):
        outside = self.root / "not-media" / "precious.mp4"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_bytes(b"keep me")
        self.lib.put("a" * 12, {
            "root": "library", "path": str(outside), "rel": "precious.mp4",
            "filename": "precious.mp4", "status": "ready",
        })
        removed, freed = self.lib.delete("a" * 12)
        self.assertTrue(outside.exists(), "deleted a file outside the media roots")
        self.assertEqual(removed, [])
        self.assertEqual(freed, 0)
        # The record still goes: it is the file that is protected, not the row.
        self.assertIsNone(self.lib.get("a" * 12))

    def test_a_traversing_path_is_refused(self):
        outside = self.root / "escape.mp4"
        outside.write_bytes(b"keep me")
        self.lib.put("a" * 12, {
            "root": "library",
            "path": str(self.cfg.library_root / ".." / "escape.mp4"),
            "rel": "escape.mp4", "filename": "escape.mp4", "status": "ready",
        })
        self.lib.delete("a" * 12)
        self.assertTrue(outside.exists())

    def test_a_variant_path_outside_the_variant_dir_is_refused(self):
        kept = self._title("c" * 12, "Show - S01E02.mp4", episode=2)
        self._title("a" * 12)
        # Pointing one title's variant at another title's video file.
        self.lib.put("a" * 12, variant_path=str(kept))
        self.lib.delete("a" * 12)
        self.assertTrue(kept.exists(), "a variant path reached outside its directory")

    def test_a_subtitle_name_cannot_contain_a_path(self):
        self._title()
        outside = self.root / "secret.vtt"
        outside.write_text("x", encoding="utf-8")
        self.lib.put("a" * 12, subtitles=[{"id": "x", "file": "../../secret.vtt"}])
        self.lib.delete("a" * 12)
        self.assertTrue(outside.exists())

    def test_posters_are_left_alone(self):
        """The poster cache is shared and keyed by title, not by file."""
        self._title()
        self.cfg.poster_dir.mkdir(parents=True, exist_ok=True)
        poster = self.cfg.poster_dir / "show.jpg"
        poster.write_bytes(b"jpeg")
        self.lib.put("a" * 12, poster="show.jpg")
        self.lib.delete("a" * 12)
        self.assertTrue(poster.exists())


class TestEmptyDirectories(DeleteCase):
    def test_an_emptied_directory_is_removed(self):
        path = self._title("a" * 12, "Show/Season 1/Show - S01E01.mp4")
        season = path.parent
        self.lib.delete("a" * 12)
        self.assertFalse(season.exists())
        self.assertFalse(season.parent.exists(), "the series folder was left behind")

    def test_a_directory_with_anything_left_in_it_stays(self):
        path = self._title("a" * 12, "Show/Season 1/Show - S01E01.mp4")
        keeper = path.parent / "notes.txt"
        keeper.write_text("mine", encoding="utf-8")
        self.lib.delete("a" * 12)
        self.assertTrue(path.parent.exists())
        self.assertTrue(keeper.exists())

    def test_the_media_root_itself_is_never_removed(self):
        self._title("a" * 12, "Show - S01E01.mp4")
        self.lib.delete("a" * 12)
        self.assertTrue(self.cfg.library_root.exists())


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestDeleteThroughTheApi(unittest.TestCase):
    """What the Delete button actually sends."""

    def setUp(self):
        from stream_server.http_server import Context
        from stream_server.pipeline import Pipeline
        from stream_server.store import JsonStore

        from .fixtures import FakeQbt, ServerThread

        self.root = Path(tempfile.mkdtemp(prefix="ss-delapi-"))
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)
        for index in (1, 2, 3):
            generate_video(
                self.cfg.library_root / f"Show - S01E0{index}.mp4", seconds=1)
        self.lib.scan(resolve_online=False)
        self.vids = sorted(self.lib.all_items())
        self.progress = JsonStore(self.cfg.state_dir / "progress.json", default={})
        pipeline = Pipeline(self.cfg, self.lib, FakeQbt())
        self.server = ServerThread(
            Context(self.cfg, self.lib, pipeline, None, self.progress))

    def tearDown(self):
        self.server.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    def _request(self, path, method="GET", body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        try:
            payload = json.dumps(body).encode() if body is not None else None
            headers = {"Content-Type": "application/json"} if payload else {}
            conn.request(method, path, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, raw
        finally:
            conn.close()

    def _post(self, body):
        status, raw = self._request("/api/delete", "POST", body)
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {}

    def _get_json(self, path):
        return json.loads(self._request(path)[1])

    def _status(self, path):
        return self._request(path)[0]

    def test_it_deletes_the_ids_it_was_given(self):
        status, result = self._post({"vids": self.vids[:2]})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["titles"], 2)
        self.assertEqual(result["files"], 2)
        self.assertGreater(result["freed"], 0)
        self.assertEqual(len(list(self.cfg.library_root.glob("*.mp4"))), 1)

    def test_a_deleted_title_stops_being_playable(self):
        vid = self.vids[0]
        self.assertEqual(self._status("/video/" + vid), 200)
        self._post({"vids": [vid]})
        self.assertEqual(self._status("/video/" + vid), 404)

    def test_saved_progress_goes_with_it(self):
        vid = self.vids[0]
        self._request("/api/progress", "POST",
                      {"vid": vid, "position": 10, "duration": 100})
        self.assertIn(vid, self._get_json("/api/progress"))
        self._post({"vids": [vid]})
        self.assertNotIn(vid, self._get_json("/api/progress"))

    def test_a_malformed_id_is_rejected_and_nothing_is_deleted(self):
        status, _ = self._post({"vids": ["../../etc/passwd"]})
        self.assertEqual(status, 400)
        self.assertEqual(len(list(self.cfg.library_root.glob("*.mp4"))), 3)

    def test_an_empty_list_is_rejected(self):
        self.assertEqual(self._post({"vids": []})[0], 400)
        self.assertEqual(self._post({})[0], 400)

    def test_an_unreasonable_number_of_ids_is_rejected(self):
        status, _ = self._post({"vids": ["a" * 12] * 501})
        self.assertEqual(status, 400)

    def test_an_id_that_is_not_in_the_library_is_not_an_error_on_its_own(self):
        status, result = self._post({"vids": [self.vids[0], "f" * 12]})
        self.assertEqual(status, 200)
        self.assertEqual(result["titles"], 1)


class TestDuplicateCopies(DeleteCase):
    """Two finished copies of one episode must behave as one title.

    The grid collapses them into a single row and only ever hands out the
    winner's id, so deleting "the episode" used to leave the loser on disk -
    unreachable, and back in the grid the moment the winner was gone.  This
    is what happened with the XviD and WEB-DL copies of Season 2.
    """

    def test_deleting_an_episode_takes_every_copy(self):
        new = self._title("a" * 12, "Show - S01E01 - Pilot.mp4")
        old = self._title("b" * 12, "Show - S01E01.mp4")

        removed, freed = self.lib.delete("a" * 12)

        self.assertFalse(new.exists())
        self.assertFalse(old.exists(), "the older copy was left on disk")
        self.assertEqual(freed, 2048 * 2)
        self.assertIsNone(self.lib.get("b" * 12))

    def test_a_different_episode_is_not_a_copy(self):
        keep = self._title("c" * 12, "Show - S01E02.mp4", episode=2)
        self._title("a" * 12)
        self.lib.delete("a" * 12)
        self.assertTrue(keep.exists())

    def test_untitled_records_are_never_treated_as_copies(self):
        """A title that did not parse must not match every other one."""
        for vid, name in (("a" * 12, "one.mp4"), ("b" * 12, "two.mp4")):
            path = self.cfg.library_root / name
            path.write_bytes(b"x" * 2048)
            self.lib.put(vid, {"root": "library", "path": str(path),
                               "rel": name, "filename": name,
                               "kind": "movie", "title": "", "status": "ready",
                               "size": 2048})
        self.lib.delete("a" * 12)
        self.assertTrue((self.cfg.library_root / "two.mp4").exists(),
                        "an unrelated untitled file was deleted")

    def test_delete_can_be_told_to_spare_an_id(self):
        keep = self._title("a" * 12, "Show - S01E01 - Pilot.mp4")
        self._title("b" * 12, "Show - S01E01.mp4")
        self.lib.delete("b" * 12, exclude={"a" * 12})
        self.assertTrue(keep.exists(), "the excluded copy was deleted")
        self.assertIsNotNone(self.lib.get("a" * 12))

    def test_duplicate_outputs_ignores_sources(self):
        self._title("a" * 12, "Show - S01E01.mp4")
        self._title("b" * 12, "Show.S01E01.mkv", root="downloads")
        self.assertEqual(self.lib.duplicate_outputs("a" * 12), [])


class TestWhichCopyWins(DeleteCase):
    """The grid must show the same copy every time it is asked."""

    def test_the_newer_copy_wins_a_tie(self):
        self._title("a" * 12, "Show - S01E01.mp4")
        self._title("b" * 12, "Show - S01E01 - Pilot.mp4")
        self.lib.put("a" * 12, mtime=1000)
        self.lib.put("b" * 12, mtime=2000)

        winners = [r["vid"] for r in self.lib.visible_items().values()]
        self.assertIn("b" * 12, winners)
        self.assertNotIn("a" * 12, winners)

    def test_the_answer_does_not_change_between_calls(self):
        self._title("a" * 12, "Show - S01E01.mp4")
        self._title("b" * 12, "Show - S01E01 - Pilot.mp4")
        # Identical in every ranked field but the id.
        for vid in ("a" * 12, "b" * 12):
            self.lib.put(vid, mtime=1234)

        first = sorted(r["vid"] for r in self.lib.visible_items().values())
        for _ in range(5):
            self.assertEqual(
                sorted(r["vid"] for r in self.lib.visible_items().values()),
                first, "the winner changed between calls")

    def test_a_playable_copy_beats_a_flagged_one(self):
        self._title("a" * 12, "Show - S01E01.mp4")
        self._title("b" * 12, "Show - S01E01 - Pilot.mp4")
        # The flagged one is newer, and must still lose.
        self.lib.put("a" * 12, status="ready", mtime=1000)
        self.lib.put("b" * 12, status="may_not_play", mtime=9999)

        winners = [r["vid"] for r in self.lib.visible_items().values()]
        self.assertIn("a" * 12, winners)


class TestNextEpisode(DeleteCase):
    """What auto-advance follows at the end of an episode."""

    def _ep(self, vid, season, episode, status="ready", title="Show"):
        name = "%s - S%02dE%02d.mp4" % (title, season, episode)
        path = self.cfg.library_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 2048)
        self.lib.put(vid, {
            "root": "library", "path": str(path), "rel": name, "filename": name,
            "kind": "series", "title": title, "series_title": title,
            "season": season, "episode": episode, "status": status,
            "size": 2048,
        })
        return path

    def test_it_finds_the_following_episode(self):
        self._ep("a" * 12, 1, 1)
        self._ep("b" * 12, 1, 2)
        nxt = self.lib.next_episode("a" * 12)
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["vid"], "b" * 12)

    def test_it_crosses_into_the_next_season(self):
        self._ep("a" * 12, 1, 7)
        self._ep("b" * 12, 2, 1)
        nxt = self.lib.next_episode("a" * 12)
        self.assertEqual(nxt["vid"], "b" * 12)

    def test_it_skips_a_gap(self):
        """A missing episode must not stop the run."""
        self._ep("a" * 12, 1, 1)
        self._ep("c" * 12, 1, 4)
        nxt = self.lib.next_episode("a" * 12)
        self.assertEqual(nxt["vid"], "c" * 12)

    def test_the_last_episode_has_no_next(self):
        self._ep("a" * 12, 1, 1)
        self.assertIsNone(self.lib.next_episode("a" * 12))

    def test_another_series_is_not_next(self):
        self._ep("a" * 12, 1, 1, title="Show")
        self._ep("b" * 12, 1, 2, title="Other")
        self.assertIsNone(self.lib.next_episode("a" * 12))

    def test_it_does_not_go_backwards(self):
        self._ep("a" * 12, 1, 2)
        self._ep("b" * 12, 1, 1)
        self.assertIsNone(self.lib.next_episode("a" * 12))

    def test_an_unconverted_episode_is_not_offered(self):
        self._ep("a" * 12, 1, 1)
        name = "Show.S01E02.mkv"
        path = self.cfg.download_root / name
        path.write_bytes(b"x" * 2048)
        self.lib.put("b" * 12, {
            "root": "downloads", "path": str(path), "rel": name,
            "filename": name, "kind": "series", "title": "Show",
            "series_title": "Show", "season": 1, "episode": 2,
            "status": "source", "size": 2048,
        })
        self.assertIsNone(self.lib.next_episode("a" * 12),
                          "auto-advance would start an unconverted file")

    def test_a_movie_has_no_next(self):
        path = self.cfg.library_root / "Film (2020).mp4"
        path.write_bytes(b"x" * 2048)
        self.lib.put("a" * 12, {
            "root": "library", "path": str(path), "rel": "Film (2020).mp4",
            "filename": "Film (2020).mp4", "kind": "movie", "title": "Film",
            "year": 2020, "status": "ready", "size": 2048,
        })
        self.assertIsNone(self.lib.next_episode("a" * 12))

    def test_it_never_offers_a_collapsed_duplicate(self):
        """The grid hides one of two copies; advance must not land on it."""
        self._ep("a" * 12, 1, 1)
        self._ep("b" * 12, 1, 2)
        dup = self.cfg.library_root / "Show - S01E02 - Pilot.mp4"
        dup.write_bytes(b"x" * 2048)
        self.lib.put("c" * 12, {
            "root": "library", "path": str(dup), "rel": dup.name,
            "filename": dup.name, "kind": "series", "title": "Show",
            "series_title": "Show", "season": 1, "episode": 2,
            "status": "ready", "size": 2048, "mtime": 9999,
        })
        nxt = self.lib.next_episode("a" * 12)
        visible = [r["vid"] for r in self.lib.visible_items().values()]
        self.assertIn(nxt["vid"], visible,
                      "advance landed on a copy the grid does not show")


class StaleSubtitleSweepCase(unittest.TestCase):
    """The subtitle cache is named after video ids, and a video's id changes
    when the pipeline relocates it. Without a sweep the old file is stranded
    and the cache only ever grows."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-sweep-"))
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)
        Path(self.cfg.subtitle_dir).mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _cached(self, name):
        path = Path(self.cfg.subtitle_dir) / name
        path.write_text("WEBVTT\n\n")
        return path

    def _episode(self, name="Show - S01E01.mp4"):
        """A real file under the library root, so a scan indexes it."""
        path = self.cfg.library_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 2048)
        return path

    def test_a_subtitle_whose_video_is_gone_is_swept(self):
        self._episode()
        stale = self._cached("0123456789ab.dl1.vtt")
        self.lib.scan(resolve_online=False)
        self.assertFalse(stale.exists(), "stale subtitle survived the scan")

    def test_a_subtitle_for_a_video_still_there_is_kept(self):
        self._episode()
        self.lib.scan(resolve_online=False)
        vid = next(iter(self.lib.all_items()))
        keeper = self._cached(f"{vid}.emb0.vtt")
        self.lib.scan(resolve_online=False)
        self.assertTrue(keeper.exists(), "a live episode lost its subtitle")

    def test_an_empty_index_sweeps_nothing(self):
        """A scan that found no files is far more likely to be a bad mount
        than an empty library, and is no reason to bin the whole cache."""
        stale = self._cached("0123456789ab.dl1.vtt")
        self.lib.scan(resolve_online=False)
        self.assertTrue(stale.exists(), "an empty scan emptied the cache")

    def test_a_track_a_live_title_lists_is_kept_whatever_it_is_named(self):
        """The pipeline pulls subtitles out of the download, then hands the
        list to the converted copy, so a live track's filename names a source
        that has since been deleted. Going by the name alone swept those."""
        self._episode()
        self.lib.scan(resolve_online=False)
        vid = next(iter(self.lib.all_items()))
        inherited = self._cached("0123456789ab.emb0.vtt")
        self.lib.put(vid, subtitles=[{"id": "emb0", "label": "ENG",
                                      "language": "eng",
                                      "file": inherited.name,
                                      "origin": "embedded"}])
        self.lib.scan(resolve_online=False)
        self.assertTrue(inherited.exists(),
                        "swept a subtitle the library still points at")

    def test_files_that_are_not_named_after_a_video_are_left_alone(self):
        self._episode()
        keepers = [self._cached(".incoming-whatever.vtt"),
                   self._cached("notes.txt"),
                   self._cached("short.vtt")]
        self.lib.scan(resolve_online=False)
        for path in keepers:
            self.assertTrue(path.exists(), f"{path.name} should not be swept")


class ReparseCase(unittest.TestCase):
    """A file already in the index never changes on disk, so an improvement
    to the filename rules has to be able to reach it anyway."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-reparse-"))
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _scan_one(self, name):
        path = self.cfg.library_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 2048)
        self.lib.scan(resolve_online=False)
        return next(iter(self.lib.all_items()))

    def test_a_title_from_an_older_parser_is_derived_again(self):
        vid = self._scan_one("Film.2011.1080p.BluRay.x264.mkv")
        record = dict(self.lib.get(vid))
        record["title"] = "Stale Title From An Old Build"
        record["parse_gen"] = 0
        self.lib.put(vid, record)
        self.lib.scan(resolve_online=False)
        self.assertEqual(self.lib.get(vid)["title"], "Film")

    def test_an_unchanged_file_is_not_reparsed_every_scan(self):
        """Re-deriving on every scan would throw away what the container
        tags and the online lookup filled in."""
        vid = self._scan_one("Film.2011.1080p.BluRay.x264.mkv")
        record = dict(self.lib.get(vid))
        record["title"] = "A Better Title From TMDB"
        self.lib.put(vid, record)
        self.lib.scan(resolve_online=False)
        self.assertEqual(self.lib.get(vid)["title"], "A Better Title From TMDB")


class FlagCodecReconcileCase(unittest.TestCase):
    """A label the setting put on a record has to come off when the setting
    changes. A file in the library never changes on disk, so nothing else
    would ever revisit it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-flags-"))
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _title(self, name, codec, status):
        """A record for a real file, under the id a scan would give it."""
        path = self.cfg.library_root / f"{name}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 2048)
        stat = path.stat()
        vid = self.lib.vid_for(path)
        with self.lib.index.mutate() as data:
            data["items"][vid] = {
                "vid": vid, "root": "library", "path": str(path),
                "rel": path.name, "filename": path.name,
                "size": stat.st_size, "mtime": int(stat.st_mtime),
                "sig": f"{stat.st_size}:{int(stat.st_mtime)}",
                "kind": "series", "series_title": "Show", "title": "Show",
                "season": 1, "episode": 1, "parse_gen": PARSE_GENERATION,
                "vcodec": codec, "status": status,
                "flagged_codec": status == "may_not_play",
            }
        self.lib.index.flush(force=True)
        return vid

    def test_dropping_a_codec_clears_the_label(self):
        vid = self._title("Show - S01E01", "hevc", "may_not_play")
        self.cfg.flag_codecs = {"av1", "vc1"}
        self.lib.scan(resolve_online=False)
        record = self.lib.get(vid)
        self.assertEqual(record["status"], "ready")
        self.assertFalse(record["flagged_codec"])

    def test_adding_a_codec_applies_the_label(self):
        vid = self._title("Show - S01E02", "vp9", "ready")
        self.cfg.flag_codecs = {"vp9"}
        self.lib.scan(resolve_online=False)
        record = self.lib.get(vid)
        self.assertEqual(record["status"], "may_not_play")
        self.assertTrue(record["flagged_codec"])

    def test_a_status_the_codec_has_no_say_in_is_left_alone(self):
        """Failed means something went wrong, not that the codec is odd."""
        vid = self._title("Show - S01E03", "hevc", "failed")
        self.cfg.flag_codecs = {"av1"}
        self.lib.scan(resolve_online=False)
        self.assertEqual(self.lib.get(vid)["status"], "failed")
