"""Subtitle conversion and classification."""

import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server import subs
from stream_server.media import MediaInfo, Stream

from .fixtures import write_config, write_srt


def sub_stream(index, codec, language="eng", title=""):
    return Stream(index=index, kind="subtitle", codec=codec,
                  language=language, title=title, type_index=index)


class TestSrtToVtt(unittest.TestCase):
    def test_header_is_added(self):
        out = subs.srt_to_vtt("1\n00:00:01,000 --> 00:00:02,000\nHello\n")
        self.assertTrue(out.startswith("WEBVTT\n\n"))

    def test_comma_becomes_dot(self):
        out = subs.srt_to_vtt("1\n00:01:02,345 --> 00:01:03,456\nHi\n")
        self.assertIn("00:01:02.345 --> 00:01:03.456", out)

    def test_single_digit_hour_is_padded(self):
        out = subs.srt_to_vtt("1\n0:00:01,000 --> 0:00:02,000\nHi\n")
        self.assertIn("00:00:01.000 --> 00:00:02.000", out)

    def test_short_milliseconds_are_padded(self):
        out = subs.srt_to_vtt("1\n00:00:01,5 --> 00:00:02,25\nHi\n")
        self.assertIn("00:00:01.500 --> 00:00:02.250", out)

    def test_bom_is_stripped(self):
        out = subs.srt_to_vtt("\ufeff1\n00:00:01,000 --> 00:00:02,000\nHi\n")
        self.assertTrue(out.startswith("WEBVTT"),
                        "a BOM before WEBVTT makes the whole file invalid")

    def test_crlf_is_normalised(self):
        out = subs.srt_to_vtt("1\r\n00:00:01,000 --> 00:00:02,000\r\nHi\r\n")
        self.assertNotIn("\r", out)

    def test_text_content_is_preserved(self):
        out = subs.srt_to_vtt("1\n00:00:01,000 --> 00:00:02,000\nLine one\nLine two\n")
        self.assertIn("Line one", out)
        self.assertIn("Line two", out)

    def test_multiple_cues(self):
        source = ("1\n00:00:01,000 --> 00:00:02,000\nOne\n\n"
                  "2\n00:00:03,000 --> 00:00:04,000\nTwo\n")
        out = subs.srt_to_vtt(source)
        self.assertIn("00:00:01.000 --> 00:00:02.000", out)
        self.assertIn("00:00:03.000 --> 00:00:04.000", out)


class TestEncodings(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-subs-"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_cp1252_file_is_read(self):
        path = self.root / "a.srt"
        path.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nCaf\xe9\n".encode("cp1252"))
        text = subs.read_text_file(path)
        self.assertIn("Caf", text)

    def test_utf8_bom_file_is_read(self):
        path = self.root / "b.srt"
        path.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n",
                        encoding="utf-8-sig")
        self.assertIn("Hi", subs.read_text_file(path))


class TestSidecarDiscovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-side-"))
        self.video = self.root / "Show.S01E01.mkv"
        self.video.write_bytes(b"x")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_exact_stem_match(self):
        write_srt(self.root / "Show.S01E01.srt")
        found = subs.find_sidecars(self.video)
        self.assertEqual(len(found), 1)

    def test_language_suffix_is_read(self):
        write_srt(self.root / "Show.S01E01.en.srt")
        found = subs.find_sidecars(self.video)
        self.assertEqual(found[0]["language"], "en")

    def test_forced_flag(self):
        write_srt(self.root / "Show.S01E01.eng.forced.srt")
        found = subs.find_sidecars(self.video)
        self.assertTrue(found[0]["forced"])
        self.assertEqual(found[0]["language"], "eng")

    def test_other_videos_subtitles_are_not_claimed(self):
        write_srt(self.root / "Show.S01E02.srt")
        self.assertEqual(subs.find_sidecars(self.video), [])

    def test_multiple_sidecars(self):
        write_srt(self.root / "Show.S01E01.en.srt")
        write_srt(self.root / "Show.S01E01.es.srt")
        self.assertEqual(len(subs.find_sidecars(self.video)), 2)

    def test_non_subtitle_files_ignored(self):
        (self.root / "Show.S01E01.nfo").write_text("x")
        (self.root / "Show.S01E01.jpg").write_bytes(b"x")
        self.assertEqual(subs.find_sidecars(self.video), [])


class TestEmbeddedClassification(unittest.TestCase):
    def test_text_tracks_are_extractable(self):
        info = MediaInfo(streams=[
            sub_stream(0, "subrip", "eng"),
            sub_stream(1, "ass", "jpn"),
            sub_stream(2, "mov_text", "eng"),
        ])
        text, skipped = subs.classify_embedded(info)
        self.assertEqual(len(text), 3)
        self.assertEqual(skipped, [])

    def test_bitmap_tracks_are_skipped_with_a_reason(self):
        info = MediaInfo(streams=[
            sub_stream(0, "hdmv_pgs_subtitle", "eng"),
            sub_stream(1, "dvd_subtitle", "eng"),
        ])
        text, skipped = subs.classify_embedded(info)
        self.assertEqual(text, [])
        self.assertEqual(len(skipped), 2)
        for entry in skipped:
            self.assertIn("OCR", entry["reason"])

    def test_mixed_tracks_split_correctly(self):
        info = MediaInfo(streams=[
            sub_stream(0, "subrip", "eng"),
            sub_stream(1, "hdmv_pgs_subtitle", "eng"),
        ])
        text, skipped = subs.classify_embedded(info)
        self.assertEqual(len(text), 1)
        self.assertEqual(len(skipped), 1)

    def test_unknown_codec_is_skipped_not_failed(self):
        info = MediaInfo(streams=[sub_stream(0, "some_future_codec")])
        text, skipped = subs.classify_embedded(info)
        self.assertEqual(text, [])
        self.assertIn("unsupported", skipped[0]["reason"])


class TestSubliminalGate(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-subl-"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_off_means_off_even_if_installed(self):
        cfg = write_config(self.root, metadata={"subliminal": "off"})
        self.assertIsNone(subs.subliminal_available(cfg))

    def test_download_returns_none_when_unavailable(self):
        cfg = write_config(self.root, metadata={"subliminal": "off"})
        self.assertIsNone(subs.download_with_subliminal(self.root / "x.mkv", cfg))


class TestCollect(unittest.TestCase):
    """collect() must save sidecars even with no embedded tracks at all."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-collect-"))
        self.cfg = write_config(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_sidecar_is_converted_and_listed(self):
        video = self.cfg.download_root / "Show.S01E01.mkv"
        video.write_bytes(b"x")
        write_srt(video.with_suffix(".en.srt"))

        tracks, skipped = subs.collect(
            video, MediaInfo(), self.cfg.subtitle_dir, "abc123", self.cfg,
            allow_download=False)

        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["origin"], "external")
        written = self.cfg.subtitle_dir / tracks[0]["file"]
        self.assertTrue(written.is_file())
        self.assertTrue(written.read_text(encoding="utf-8").startswith("WEBVTT"))

    def test_no_subtitles_is_not_an_error(self):
        video = self.cfg.download_root / "Bare.S01E01.mkv"
        video.write_bytes(b"x")
        tracks, skipped = subs.collect(
            video, MediaInfo(), self.cfg.subtitle_dir, "abc123", self.cfg,
            allow_download=False)
        self.assertEqual(tracks, [])
        self.assertEqual(skipped, [])


if __name__ == "__main__":
    unittest.main()


class TestOnDemandService(unittest.TestCase):
    """Subtitles must come back in the request itself, not via a queue."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-ondemand-"))
        self.cfg = write_config(self.root)
        from stream_server.library import Library
        self.lib = Library(self.cfg, resolver=None)
        self.service = subs.Service(self.cfg, self.lib)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _add_video(self, name="Show.S01E01.mkv"):
        from .fixtures import HAVE_FFMPEG, generate_video
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg needed")
        path = self.cfg.library_root / name
        generate_video(path, seconds=1)
        self.lib.scan(resolve_online=False)
        return path, next(iter(self.lib.all_items()))

    def test_sidecar_is_returned_in_the_first_call(self):
        path, vid = self._add_video()
        write_srt(path.with_suffix(".en.srt"))

        result = self.service.ensure(vid, wait=20.0)

        self.assertIsNotNone(result)
        self.assertFalse(result["pending"], "local extraction must not be deferred")
        self.assertEqual(len(result["tracks"]), 1)
        self.assertEqual(result["tracks"][0]["origin"], "external")

    def test_second_call_is_served_from_cache(self):
        path, vid = self._add_video()
        write_srt(path.with_suffix(".en.srt"))
        self.service.ensure(vid, wait=20.0)

        again = self.service.ensure(vid, wait=0.0)
        self.assertFalse(again["pending"])
        self.assertEqual(len(again["tracks"]), 1)

    def test_no_subtitles_is_recorded_not_retried_forever(self):
        path, vid = self._add_video("Bare.S01E01.mkv")
        first = self.service.ensure(vid, wait=20.0)
        self.assertEqual(first["tracks"], [])
        self.assertFalse(first["pending"])
        self.assertTrue(self.lib.get(vid).get("subs_checked"))

        # A second call must answer from the recorded result immediately.
        again = self.service.ensure(vid, wait=0.0)
        self.assertFalse(again["pending"])

    def test_unknown_id_returns_none(self):
        self.assertIsNone(self.service.ensure("deadbeefcafe", wait=0.0))

    def test_concurrent_callers_share_one_job(self):
        import threading as _t
        path, vid = self._add_video()
        write_srt(path.with_suffix(".en.srt"))
        results = []

        def call():
            results.append(self.service.ensure(vid, wait=20.0))

        threads = [_t.Thread(target=call) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(results), 5)
        for result in results:
            self.assertEqual(len(result["tracks"]), 1)
        # One vtt per track, not five copies.
        self.assertEqual(len(list(self.cfg.subtitle_dir.glob("*.vtt"))), 1)

    def test_prefetch_does_not_block(self):
        path, vid = self._add_video()
        write_srt(path.with_suffix(".en.srt"))
        import time as _time
        started = _time.monotonic()
        self.assertTrue(self.service.prefetch(vid))
        self.assertLess(_time.monotonic() - started, 2.0)
