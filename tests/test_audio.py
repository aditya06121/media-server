"""Multiple audio tracks: keeping them, listing them, and switching between them.

The switching itself is done by building a copy whose only audio track is the
chosen one, because HTMLMediaElement.audioTracks - the obvious way to do this
in a browser - is not implemented in Chromium, which is what the Fire TV and
Chrome both are.  So these tests care about two things: that the remux stops
throwing tracks away, and that a variant really does come out carrying the
track that was asked for.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server import media
from stream_server.http_server import _audio_tracks_json
from stream_server.library import Library
from stream_server.pipeline import Pipeline

from .fixtures import HAVE_FFMPEG, FakeQbt, generate_video, write_config

THREE_TRACKS = [
    {"codec": "aac", "channels": 2, "lang": "eng"},
    {"codec": "ac3", "channels": 6, "lang": "hin", "title": "Dubbed"},
    {"codec": "aac", "channels": 2, "lang": "und", "title": "Commentary"},
]


class TestTrackLabels(unittest.TestCase):
    """What the switcher shows for each track. No ffmpeg needed."""

    def test_language_and_channel_layout(self):
        labels = [t["label"] for t in _audio_tracks_json({"audio_streams": [
            {"lang": "eng", "channels": 2, "codec": "aac"},
            {"lang": "hin", "channels": 6, "codec": "ac3"},
            {"lang": "ja", "channels": 1, "codec": "aac"},
        ]})]
        self.assertEqual(labels, ["English stereo", "Hindi 5.1", "Japanese mono"])

    def test_a_title_is_appended(self):
        labels = [t["label"] for t in _audio_tracks_json({"audio_streams": [
            {"lang": "eng", "channels": 2, "codec": "aac", "title": "Commentary"},
        ]})]
        self.assertEqual(labels, ["English stereo - Commentary"])

    def test_unknown_and_missing_languages_do_not_invent_one(self):
        labels = [t["label"] for t in _audio_tracks_json({"audio_streams": [
            {"lang": "und", "channels": 2, "codec": "aac"},
            {"lang": "", "channels": 0, "codec": "aac"},
            {"lang": "qqq", "channels": 2, "codec": "aac"},
        ]})]
        self.assertEqual(labels, ["stereo", "Track 2", "QQQ stereo"])

    def test_positions_are_mapped_order_not_source_index(self):
        tracks = _audio_tracks_json({"audio_streams": [
            {"i": 3, "lang": "eng", "channels": 2}, {"i": 7, "lang": "hin", "channels": 2},
        ]})
        self.assertEqual([t["track"] for t in tracks], [0, 1])

    def test_no_audio_means_no_switcher(self):
        self.assertEqual(_audio_tracks_json({}), [])


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestAudioTracksSurviveRemux(unittest.TestCase):
    """The remux used to keep only the first track, which destroyed the rest."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-audio-"))
        self.cfg = write_config(self.root)
        self.src = self.cfg.download_root / "Show.S01E01.mkv"
        generate_video(self.src, seconds=1, audio_tracks=THREE_TRACKS)
        self.info = media.probe(self.src, self.cfg.ffprobe)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _remux(self):
        out = self.root / "out.mp4"
        media.run(media.build_remux_command(self.src, out, self.info, self.cfg),
                  timeout=300)
        return out, media.probe(out, self.cfg.ffprobe)

    def test_every_track_is_carried_over(self):
        _, out = self._remux()
        self.assertEqual(len(out.audio), 3)

    def test_languages_are_preserved(self):
        _, out = self._remux()
        self.assertEqual([a.language for a in out.audio][:2], ["eng", "hin"])

    def test_surround_is_downmixed_but_stereo_aac_is_copied(self):
        """Each track is judged on its own, so one odd track does not force a
        re-encode of the others."""
        command = media.build_remux_command(self.src, self.root / "x.mp4",
                                            self.info, self.cfg)
        self.assertIn("copy", command[command.index("-c:a:0") + 1])
        self.assertEqual(command[command.index("-c:a:1") + 1], "aac")
        self.assertEqual(command[command.index("-ac:a:1") + 1], "2")
        _, out = self._remux()
        self.assertTrue(all(a.channels <= 2 for a in out.audio))

    def test_verification_catches_a_dropped_track(self):
        out, _ = self._remux()
        ok, _ = media.verify_output(self.info, out, self.cfg, expect_audio=3)
        self.assertTrue(ok)
        ok, reason = media.verify_output(self.info, out, self.cfg, expect_audio=4)
        self.assertFalse(ok)
        self.assertIn("audio track", reason)

    def test_a_single_track_file_still_works(self):
        plain = self.cfg.download_root / "Plain.S01E01.mkv"
        generate_video(plain, seconds=1)
        info = media.probe(plain, self.cfg.ffprobe)
        out = self.root / "plain.mp4"
        media.run(media.build_remux_command(plain, out, info, self.cfg), timeout=300)
        self.assertEqual(len(media.probe(out, self.cfg.ffprobe).audio), 1)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestAudioVariant(unittest.TestCase):
    """The file that actually makes switching work in a browser."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-variant-"))
        self.cfg = write_config(self.root)
        src = self.cfg.library_root / "Show.S01E01.mp4"
        generate_video(src, seconds=1, audio_tracks=THREE_TRACKS)
        self.src = src
        self.info = media.probe(src, self.cfg.ffprobe)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _variant(self, track=0, delay_ms=0):
        dst = self.root / f"v{track}.{delay_ms}.mp4"
        media.run(media.build_audio_variant_command(
            self.src, dst, self.info, self.cfg, track=track, delay_ms=delay_ms),
            timeout=300)
        return media.probe(dst, self.cfg.ffprobe)

    def test_the_variant_has_exactly_one_audio_track(self):
        self.assertEqual(len(self._variant(track=1).audio), 1)

    def test_it_is_the_track_that_was_asked_for(self):
        self.assertEqual(self._variant(track=0).audio[0].language, "eng")
        self.assertEqual(self._variant(track=1).audio[0].language, "hin")

    def test_no_delay_means_no_audio_re_encode(self):
        """After a remux every track is stereo AAC, so this should be a copy -
        which is what makes switching quick enough to wait for."""
        command = media.build_audio_variant_command(
            self.src, self.root / "c.mp4", self.info, self.cfg, track=0)
        self.assertEqual(command[command.index("-c:a") + 1], "copy")
        self.assertNotIn("-af", command)

    def test_video_is_never_re_encoded(self):
        for delay in (0, 500, -500):
            command = media.build_audio_variant_command(
                self.src, self.root / "v.mp4", self.info, self.cfg,
                track=1, delay_ms=delay)
            self.assertEqual(command[command.index("-c:v") + 1], "copy")

    def test_a_delay_forces_an_audio_re_encode(self):
        command = media.build_audio_variant_command(
            self.src, self.root / "d.mp4", self.info, self.cfg, track=1, delay_ms=400)
        self.assertEqual(command[command.index("-c:a") + 1], "aac")
        self.assertEqual(command[command.index("-af") + 1], "adelay=400:all=1")

    def test_track_and_delay_combine_in_one_file(self):
        """They share the record's one variant slot, so they have to."""
        out = self._variant(track=1, delay_ms=300)
        self.assertEqual(len(out.audio), 1)
        self.assertEqual(out.audio[0].language, "hin")

    def test_a_negative_delay_trims(self):
        command = media.build_audio_variant_command(
            self.src, self.root / "n.mp4", self.info, self.cfg, delay_ms=-250)
        self.assertIn("atrim=start=0.250", command[command.index("-af") + 1])

    def test_a_track_that_does_not_exist_is_refused(self):
        with self.assertRaises(media.MediaError) as caught:
            media.build_audio_variant_command(
                self.src, self.root / "z.mp4", self.info, self.cfg, track=9)
        self.assertIn("does not exist", str(caught.exception))

    def test_a_file_with_no_audio_is_refused(self):
        silent = media.MediaInfo(path=str(self.src), duration=1.0, streams=[])
        with self.assertRaises(media.MediaError):
            media.build_audio_variant_command(
                self.src, self.root / "s.mp4", silent, self.cfg)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate test media")
class TestSwitchingThroughThePipeline(unittest.TestCase):
    """The request the UI actually makes, end to end."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-switch-"))
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)
        self.pipeline = Pipeline(self.cfg, self.lib, FakeQbt())
        self.pipeline._stop.set()
        generate_video(self.cfg.library_root / "Show.S01E01.mkv",
                       seconds=1, audio_tracks=THREE_TRACKS)
        self.lib.scan(resolve_online=False)
        self.vid = next(iter(self.lib.all_items()))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_the_scan_records_every_track(self):
        streams = self.lib.get(self.vid)["audio_streams"]
        self.assertEqual(len(streams), 3)
        self.assertEqual(streams[1]["lang"], "hin")
        self.assertEqual(streams[1]["title"], "Dubbed")

    def test_switching_produces_a_variant_and_points_playback_at_it(self):
        self.pipeline._do_audio_variant(self.vid, track=1)
        record = self.lib.get(self.vid)
        self.assertEqual(record["audio_track"], 1)
        variant = Path(record["play_path"])
        self.assertTrue(variant.is_file())
        self.assertEqual(variant.parent, self.cfg.variant_dir)
        out = media.probe(variant, self.cfg.ffprobe)
        self.assertEqual(len(out.audio), 1)
        self.assertEqual(out.audio[0].language, "hin")

    def test_track_zero_with_no_delay_needs_no_variant(self):
        """The file already plays track 0 at its own timing."""
        self.pipeline._do_audio_variant(self.vid, track=1)
        first = self.lib.get(self.vid)["play_path"]
        self.pipeline._do_audio_variant(self.vid, track=0)
        record = self.lib.get(self.vid)
        self.assertIsNone(record["play_path"])
        self.assertEqual(record["audio_track"], 0)
        self.assertFalse(Path(first).exists(), "the old variant was left behind")

    def test_a_delay_survives_a_track_change(self):
        """Either argument left out keeps what the record already has, or the
        second request would silently undo the first."""
        self.pipeline._do_audio_variant(self.vid, delay_ms=200)
        self.pipeline._do_audio_variant(self.vid, track=2)
        record = self.lib.get(self.vid)
        self.assertEqual(record["audio_delay_ms"], 200)
        self.assertEqual(record["audio_track"], 2)
        self.assertIn("a2.+200ms", record["play_path"])

    def test_only_one_variant_is_kept_per_title(self):
        self.pipeline._do_audio_variant(self.vid, track=1)
        self.pipeline._do_audio_variant(self.vid, track=2)
        kept = sorted(p.name for p in self.cfg.variant_dir.glob("*.mp4"))
        self.assertEqual(len(kept), 1, kept)
        self.assertIn("a2", kept[0])

    def test_a_track_beyond_the_file_is_rejected_without_a_variant(self):
        self.pipeline._do_audio_variant(self.vid, track=9)
        record = self.lib.get(self.vid)
        self.assertIsNone(record.get("play_path"))
        self.assertIn("does not exist", self.pipeline.last_error)
        self.assertEqual(list(self.cfg.variant_dir.glob("*.mp4")), [])

    def test_the_title_endpoint_lists_the_tracks(self):
        tracks = _audio_tracks_json(self.lib.get(self.vid))
        self.assertEqual([t["track"] for t in tracks], [0, 1, 2])
        self.assertEqual(tracks[1]["label"], "Hindi 5.1 - Dubbed")


class TestTitleRescue(unittest.TestCase):
    """MP4 cannot store a per-track title at all.

    ffmpeg's mov muxer drops it even when it is passed explicitly, so once a
    file has been remuxed, re-probing it can never recover "Commentary" or
    "Dubbed".  The names have to be carried across from the source's probe,
    while codec and channel counts still come from the output, because tracks
    may have been converted on the way in.
    """

    def test_titles_come_from_the_source_and_the_rest_from_the_output(self):
        merged = Pipeline._merge_audio_titles(
            {"audio": [{"codec": "aac", "channels": 2, "lang": "eng", "title": ""},
                       {"codec": "aac", "channels": 2, "lang": "hin", "title": ""}]},
            {"audio_streams": [{"codec": "aac", "channels": 2, "lang": "eng",
                                "title": "Original"},
                               {"codec": "ac3", "channels": 6, "lang": "hin",
                                "title": "Dubbed"}]})
        self.assertEqual([s["title"] for s in merged], ["Original", "Dubbed"])
        # Channels and codec describe what was produced, not the source.
        self.assertEqual([s["channels"] for s in merged], [2, 2])
        self.assertEqual([s["codec"] for s in merged], ["aac", "aac"])

    def test_a_language_the_output_kept_is_not_overwritten(self):
        merged = Pipeline._merge_audio_titles(
            {"audio": [{"codec": "aac", "channels": 2, "lang": "eng", "title": ""}]},
            {"audio_streams": [{"lang": "hin", "title": "x"}]})
        self.assertEqual(merged[0]["lang"], "eng")

    def test_the_probe_cache_entry_is_not_mutated(self):
        probe = {"audio": [{"codec": "aac", "channels": 2, "lang": "", "title": ""}]}
        Pipeline._merge_audio_titles(
            probe, {"audio_streams": [{"lang": "eng", "title": "Commentary"}]})
        self.assertEqual(probe["audio"][0]["title"], "",
                         "the shared probe cache entry was written through")

    def test_it_copes_with_a_source_that_was_never_probed(self):
        merged = Pipeline._merge_audio_titles(
            {"audio": [{"codec": "aac", "channels": 2, "lang": "eng", "title": ""}]},
            {})
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["title"], "")

    def test_it_copes_with_fewer_source_tracks_than_output_tracks(self):
        merged = Pipeline._merge_audio_titles(
            {"audio": [{"lang": "eng", "title": ""}, {"lang": "hin", "title": ""}]},
            {"audio_streams": [{"lang": "eng", "title": "Only one"}]})
        self.assertEqual([s["title"] for s in merged], ["Only one", ""])
