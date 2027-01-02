"""Subtitle conversion and classification."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server import subs
from stream_server.library import Library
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

    def test_download_returns_nothing_when_unavailable(self):
        cfg = write_config(self.root, metadata={"subliminal": "off"})
        self.assertEqual(subs.download_with_subliminal(self.root / "x.mkv", cfg), [])

    def test_no_providers_offered_when_unavailable(self):
        cfg = write_config(self.root, metadata={"subliminal": "off"})
        self.assertEqual(subs.available_providers(cfg), [])


class TestLanguageValidation(unittest.TestCase):
    def test_accepts_real_codes(self):
        for code in ("en", "eng", "hi", "pt-BR", "zh-Hans"):
            self.assertTrue(subs.valid_language(code), code)

    def test_rejects_anything_else(self):
        for code in ("", None, "../etc/passwd", "en;rm -rf /", "e", "english-x" * 5,
                     "../../..", "en en"):
            self.assertFalse(subs.valid_language(code), repr(code))


class TestProviderDiscovery(unittest.TestCase):
    """Debian ships subliminal 2.2 and PyPI 2.8 with different provider
    lists and flags, so the list is parsed from --help, never hardcoded."""

    def test_parses_the_provider_list_from_help(self):
        sample = ("Options: -l, --language LANGUAGE Language as IETF code "
                  "-p, --provider [ALL|addic7ed|opensubtitles|podnapisi|tvsubtitles] "
                  "Provider to use -d, --directory DIR Directory")
        match = subs._PROVIDER_RE.search(sample)
        self.assertIsNotNone(match)
        names = [p for p in match.group(1).split("|") if p != "ALL"]
        self.assertEqual(names, ["addic7ed", "opensubtitles", "podnapisi",
                                 "tvsubtitles"])

    def test_missing_provider_line_yields_no_providers(self):
        self.assertIsNone(subs._PROVIDER_RE.search("Options: -l, --language LANGUAGE"))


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

    def test_a_track_whose_file_has_gone_is_forgotten(self):
        """A track is a pointer into a cache that gets swept, so it can
        outlive its file. Left in place it is a subtitle option that serves
        a 404, and it also convinces the service there is nothing to find."""
        path, vid = self._add_video()
        write_srt(path.with_suffix(".en.srt"))
        first = self.service.ensure(vid, wait=20.0)
        self.assertEqual(len(first["tracks"]), 1)

        cached = Path(self.cfg.subtitle_dir) / first["tracks"][0]["file"]
        cached.unlink()
        path.with_suffix(".en.srt").unlink()

        again = self.service.ensure(vid, wait=20.0)
        self.assertEqual(again["tracks"], [],
                         "a track with no file is still being offered")
        self.assertEqual(self.lib.get(vid).get("subtitles"), [])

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


STUB_SUBLIMINAL = r"""#!/usr/bin/env python3
'''A stand-in for the subliminal CLI, so the download path can be tested
without touching OpenSubtitles or the network.'''
import sys, os
from pathlib import Path

HELP = (
    "Usage: subliminal download [OPTIONS] PATH...\n"
    "Options:\n"
    "  -l, --language LANGUAGE  Language as IETF code\n"
    "  -p, --provider [ALL|addic7ed|opensubtitles|podnapisi|tvsubtitles]\n"
    "  -d, --directory DIR      Directory where to save subtitles\n"
    "  -f, --force              Force download\n"
)

args = sys.argv[1:]
if "--help" in args:
    print(HELP)
    sys.exit(0)

lang, directory, providers, paths = "en", None, [], []
i = 1
while i < len(args):
    a = args[i]
    if a in ("-l", "--language"):
        i += 1; lang = args[i]
    elif a in ("-p", "--provider"):
        i += 1; providers.append(args[i])
    elif a in ("-d", "--directory"):
        i += 1; directory = args[i]
    elif a in ("-f", "--force"):
        pass
    else:
        paths.append(a)
    i += 1

# Appended, not overwritten: a fallback chain makes several calls and each
# one has to stay visible to the test.
with open(os.environ["STUB_LOG"], "a") as handle:
    handle.write(f"lang={lang} providers={','.join(providers)} dir={bool(directory)}\n")

if os.environ.get("STUB_FIND") == "0":
    print("0 subtitle downloaded")
    sys.exit(0)

# Only this provider has the subtitle; everything else comes back empty.
only = os.environ.get("STUB_OK_PROVIDER")
if only and only not in providers:
    print("0 subtitle downloaded")
    sys.exit(0)

for p in paths:
    stem = Path(p).stem
    out = Path(directory or Path(p).parent) / f"{stem}.{lang}.srt"
    out.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nStub subtitle in " + lang + "\n",
        encoding="utf-8")
print("1 subtitle downloaded")
"""


class TestDownloadPath(unittest.TestCase):
    """The whole download chain with a stubbed CLI: no network involved."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-dl-"))
        self.cfg = write_config(self.root, metadata={"subliminal": "auto"})
        binary = self.cfg.state_dir / "venv" / "bin" / "subliminal"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text(STUB_SUBLIMINAL, encoding="utf-8")
        binary.chmod(0o755)
        self.binary = binary
        self.log = self.root / "stub.log"
        os.environ["STUB_LOG"] = str(self.log)
        os.environ.pop("STUB_FIND", None)
        os.environ.pop("STUB_OK_PROVIDER", None)
        subs._HELP_CACHE.clear()

        from stream_server.library import Library
        self.lib = Library(self.cfg, resolver=None)
        self.service = subs.Service(self.cfg, self.lib)

    def tearDown(self):
        os.environ.pop("STUB_LOG", None)
        os.environ.pop("STUB_FIND", None)
        os.environ.pop("STUB_OK_PROVIDER", None)
        subs._HELP_CACHE.clear()
        shutil.rmtree(self.root, ignore_errors=True)

    def _video(self, name="Show.S01E01.mkv"):
        from .fixtures import HAVE_FFMPEG, generate_video
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg needed")
        path = self.cfg.library_root / name
        generate_video(path, seconds=1)
        self.lib.scan(resolve_online=False)
        return path, next(iter(self.lib.all_items()))

    def test_binary_is_discovered_in_the_state_venv(self):
        self.assertEqual(subs.subliminal_available(self.cfg), str(self.binary))

    def test_providers_come_from_the_cli_not_a_hardcoded_list(self):
        self.assertEqual(subs.available_providers(self.cfg),
                         ["addic7ed", "opensubtitles", "podnapisi", "tvsubtitles"])

    def test_download_produces_a_usable_vtt_track(self):
        path, vid = self._video()
        result = self.service.ensure(vid, wait=30.0, allow_download=True,
                                     language="en")
        self.assertFalse(result["pending"])
        self.assertEqual(len(result["tracks"]), 1)
        track = result["tracks"][0]
        self.assertEqual(track["origin"], "subliminal")
        written = self.cfg.subtitle_dir / track["file"]
        text = written.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("WEBVTT"))
        self.assertIn("00:00:01.000 --> 00:00:02.000", text)

    def test_language_and_provider_reach_the_cli(self):
        path, vid = self._video()
        self.service.ensure(vid, wait=30.0, allow_download=True,
                            language="hi", providers=["opensubtitles"])
        logged = self.log.read_text()
        self.assertIn("lang=hi", logged)
        self.assertIn("providers=opensubtitles", logged)
        self.assertIn("dir=True", logged,
                      "subtitles must go to a temp dir, not next to the video")

    def test_media_folder_is_not_littered(self):
        path, vid = self._video()
        self.service.ensure(vid, wait=30.0, allow_download=True, language="en")
        strays = [p.name for p in self.cfg.library_root.iterdir()
                  if p.suffix.lower() in subs.SIDECAR_EXTS]
        self.assertEqual(strays, [])

    def test_staging_copies_are_cleaned_up(self):
        path, vid = self._video()
        self.service.ensure(vid, wait=30.0, allow_download=True, language="en")
        leftovers = list(self.cfg.subtitle_dir.glob(".incoming-*"))
        self.assertEqual(leftovers, [])

    def test_results_accumulate_across_searches(self):
        path, vid = self._video()
        first = self.service.ensure(vid, wait=30.0, allow_download=True,
                                    language="en")
        second = self.service.ensure(vid, wait=30.0, allow_download=True,
                                     language="hi")
        self.assertEqual(len(first["tracks"]), 1)
        self.assertEqual(len(second["tracks"]), 2,
                         "a second search must add to the list, not replace it")
        self.assertEqual(sorted(t["language"] for t in second["tracks"]),
                         ["en", "hi"])
        self.assertEqual(len({t["id"] for t in second["tracks"]}), 2)

    def test_the_same_combination_is_not_searched_twice(self):
        path, vid = self._video()
        self.service.ensure(vid, wait=30.0, allow_download=True, language="en")
        self.log.unlink()
        self.service.ensure(vid, wait=30.0, allow_download=True, language="en")
        self.assertFalse(self.log.exists(),
                         "the CLI should not run again for a combination already tried")

    def test_a_different_provider_is_a_new_combination(self):
        path, vid = self._video()
        self.service.ensure(vid, wait=30.0, allow_download=True, language="en")
        self.log.unlink()
        self.service.ensure(vid, wait=30.0, allow_download=True, language="en",
                            providers=["podnapisi"])
        self.assertTrue(self.log.exists())
        self.assertIn("providers=podnapisi", self.log.read_text())

    def test_finding_nothing_is_handled(self):
        os.environ["STUB_FIND"] = "0"
        path, vid = self._video()
        result = self.service.ensure(vid, wait=30.0, allow_download=True,
                                     language="en")
        self.assertEqual(result["tracks"], [])
        self.assertFalse(result["pending"])

    def test_odd_language_never_reaches_the_cli(self):
        path, vid = self._video()
        out = subs.download_with_subliminal(path, self.cfg, language="../../etc")
        self.assertEqual(out, [])
        self.assertFalse(self.log.exists())


class TestAutoDownload(unittest.TestCase):
    """Fetching a subtitle without being asked, and retrying on failure.

    The point of the retry chain is that one provider being down or rate
    limiting the request should not look the same as the subtitle not
    existing, so these check both that the fallbacks happen and that they
    stop as soon as something works.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-auto-"))
        self.cfg = write_config(self.root, metadata={"subliminal": "auto"})
        binary = self.cfg.state_dir / "venv" / "bin" / "subliminal"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text(STUB_SUBLIMINAL, encoding="utf-8")
        binary.chmod(0o755)
        self.log = self.root / "stub.log"
        os.environ["STUB_LOG"] = str(self.log)
        os.environ.pop("STUB_FIND", None)
        os.environ.pop("STUB_OK_PROVIDER", None)
        subs._HELP_CACHE.clear()

        from stream_server.library import Library
        self.lib = Library(self.cfg, resolver=None)
        self.service = subs.Service(self.cfg, self.lib)

    def tearDown(self):
        for name in ("STUB_LOG", "STUB_FIND", "STUB_OK_PROVIDER"):
            os.environ.pop(name, None)
        subs._HELP_CACHE.clear()
        shutil.rmtree(self.root, ignore_errors=True)

    def _video(self, name="Auto.S01E01.mkv"):
        from .fixtures import HAVE_FFMPEG, generate_video
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg needed")
        generate_video(self.cfg.library_root / name, seconds=1)
        self.lib.scan(resolve_online=False)
        return next(iter(self.lib.all_items()))

    def _attempts(self):
        if not self.log.exists():
            return []
        return [line for line in self.log.read_text().splitlines() if line.strip()]

    def test_a_video_with_no_subtitles_gets_one_fetched(self):
        vid = self._video()
        result = self.service.ensure(vid, wait=20.0)
        self.assertEqual(len(result["tracks"]), 1, result)
        self.assertEqual(result["tracks"][0]["origin"], "subliminal")
        self.assertTrue(self.lib.get(vid)["subs_auto"])

    def test_the_first_search_asks_every_provider_at_once(self):
        self.service.ensure(self._video(), wait=20.0)
        attempts = self._attempts()
        self.assertEqual(len(attempts), 1, attempts)
        self.assertIn("providers=", attempts[0])
        self.assertNotIn("providers=opensubtitles", attempts[0])

    def test_it_falls_back_to_individual_providers(self):
        """The combined search finds nothing; a single provider has it.

        addic7ed is the first provider the stub advertises, so it is the
        first fallback the chain reaches under the default budget of 3.
        """
        os.environ["STUB_OK_PROVIDER"] = "addic7ed"
        vid = self._video()
        result = self.service.ensure(vid, wait=30.0)
        attempts = self._attempts()
        self.assertEqual(len(attempts), 2, attempts)
        self.assertIn("providers=addic7ed", attempts[1])
        self.assertEqual(len(result["tracks"]), 1, result)
        self.assertIn("addic7ed", result["tracks"][0]["label"].lower())

    def test_a_later_provider_is_reached_when_the_budget_allows(self):
        os.environ["STUB_OK_PROVIDER"] = "tvsubtitles"
        self.cfg.auto_subtitle_attempts = 9
        vid = self._video()
        result = self.service.ensure(vid, wait=40.0)
        self.assertEqual(len(result["tracks"]), 1, result)
        self.assertIn("tvsubtitles", result["tracks"][0]["label"].lower())

    def test_searching_stops_at_the_first_success(self):
        """A working first search must not cost any extra requests."""
        self.service.ensure(self._video(), wait=20.0)
        self.assertEqual(len(self._attempts()), 1)

    def test_attempts_are_capped_by_config(self):
        self.cfg.auto_subtitle_attempts = 2
        os.environ["STUB_FIND"] = "0"
        vid = self._video()
        self.service.ensure(vid, wait=30.0)
        self.assertEqual(len(self._attempts()), 2, self._attempts())
        self.assertEqual(self.lib.get(vid)["subtitles"], [])

    def test_a_file_with_nothing_anywhere_is_not_searched_again(self):
        os.environ["STUB_FIND"] = "0"
        vid = self._video()
        self.service.ensure(vid, wait=30.0)
        first = len(self._attempts())
        self.assertGreater(first, 0)
        self.service.ensure(vid, wait=30.0)
        self.assertEqual(len(self._attempts()), first,
                         "the search ran again for a file already exhausted")

    def test_auto_off_means_no_network_at_all(self):
        self.cfg.auto_subtitles = False
        service = subs.Service(self.cfg, self.lib)
        vid = self._video()
        result = service.ensure(vid, wait=20.0)
        self.assertEqual(result["tracks"], [])
        self.assertEqual(self._attempts(), [])
        self.assertFalse(service.options()["auto"])

    def test_a_local_subtitle_wins_and_nothing_is_downloaded(self):
        vid = self._video("Local.S01E02.mkv")
        path = Path(self.lib.get(vid)["path"])
        write_srt(path.with_suffix(".srt"))
        result = self.service.ensure(vid, wait=20.0)
        self.assertEqual(len(result["tracks"]), 1)
        self.assertNotEqual(result["tracks"][0]["origin"], "subliminal")
        self.assertEqual(self._attempts(), [])


class TestSubtitleOffset(unittest.TestCase):
    """The offset is only remembered here; the player does the shifting."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-suboff-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)
        path = self.cfg.library_root / "Show - S01E01.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 2048)
        self.lib.put("a" * 12, {
            "root": "library", "path": str(path), "rel": path.name,
            "filename": path.name, "kind": "series", "title": "Show",
            "series_title": "Show", "season": 1, "episode": 1,
            "status": "ready", "size": 2048,
        })

    def test_it_defaults_to_no_offset(self):
        self.assertEqual((self.lib.get("a" * 12) or {}).get("sub_offset_ms", 0), 0)

    def test_it_survives_being_written_and_read(self):
        self.lib.put("a" * 12, sub_offset_ms=-2500)
        self.assertEqual(self.lib.get("a" * 12)["sub_offset_ms"], -2500)

    def test_it_does_not_disturb_the_rest_of_the_record(self):
        self.lib.put("a" * 12, sub_offset_ms=1500)
        record = self.lib.get("a" * 12)
        self.assertEqual(record["episode"], 1)
        self.assertEqual(record["status"], "ready")
