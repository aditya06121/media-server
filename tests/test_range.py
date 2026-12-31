"""HTTP Range handling and path-traversal defences.

The pure parse_range() cases run anywhere.  The end-to-end cases boot the real
server against a generated clip and use http.client directly, so the exact
request line we intend is what goes over the wire - urllib would normalise a
traversal attempt before it ever reached the server.
"""

import http.client
import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server.http_server import Context, parse_range
from stream_server.library import Library
from stream_server.pipeline import Pipeline
from stream_server.store import JsonStore

from . import fixtures
from .fixtures import HAVE_FFMPEG, FakeQbt, ServerThread, generate_video, write_config


class TestParseRange(unittest.TestCase):
    SIZE = 1000

    def test_absent_or_junk_is_ignored(self):
        for header in [None, "", "   ", "items=0-10", "bytes=", "bytes=abc",
                       "bytes=-", "bytes=1-2-3", "bytes=x-y"]:
            self.assertIsNone(parse_range(header, self.SIZE), repr(header))

    def test_closed_range(self):
        self.assertEqual(parse_range("bytes=0-99", self.SIZE), (0, 99))
        self.assertEqual(parse_range("bytes=100-199", self.SIZE), (100, 199))

    def test_single_byte(self):
        self.assertEqual(parse_range("bytes=5-5", self.SIZE), (5, 5))

    def test_open_ended(self):
        self.assertEqual(parse_range("bytes=900-", self.SIZE), (900, 999))
        self.assertEqual(parse_range("bytes=0-", self.SIZE), (0, 999))

    def test_suffix(self):
        self.assertEqual(parse_range("bytes=-50", self.SIZE), (950, 999))

    def test_suffix_larger_than_file_clamps(self):
        self.assertEqual(parse_range("bytes=-5000", self.SIZE), (0, 999))

    def test_end_past_eof_clamps(self):
        self.assertEqual(parse_range("bytes=990-5000", self.SIZE), (990, 999))

    def test_unsatisfiable(self):
        self.assertEqual(parse_range("bytes=1000-", self.SIZE), "unsatisfiable")
        self.assertEqual(parse_range("bytes=5000-6000", self.SIZE), "unsatisfiable")
        self.assertEqual(parse_range("bytes=-0", self.SIZE), "unsatisfiable")
        self.assertEqual(parse_range("bytes=10-5", self.SIZE), "unsatisfiable")

    def test_empty_file(self):
        self.assertEqual(parse_range("bytes=0-10", 0), "unsatisfiable")

    def test_multi_range_declines(self):
        self.assertEqual(parse_range("bytes=0-9,20-29", self.SIZE), "multi")

    def test_case_insensitive_unit(self):
        self.assertEqual(parse_range("BYTES=0-9", self.SIZE), (0, 9))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate a test clip")
class TestRangeOverHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="ss-range-"))
        cls.cfg = write_config(cls.root)
        cls.video = generate_video(
            cls.cfg.library_root / "Dune Part Two (2024)" / "Dune Part Two (2024).mp4",
            seconds=2)
        cls.payload = cls.video.read_bytes()
        cls.size = len(cls.payload)

        cls.lib = Library(cls.cfg, resolver=None)
        cls.lib.scan(resolve_online=False)
        cls.vid = next(iter(cls.lib.all_items()))

        progress = JsonStore(cls.cfg.state_dir / "progress.json", default={})
        client = FakeQbt()
        pipeline = Pipeline(cls.cfg, cls.lib, client)
        ctx = Context(cls.cfg, cls.lib, pipeline, None, progress)
        cls.server = ServerThread(ctx)

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        shutil.rmtree(cls.root, ignore_errors=True)

    def request(self, path, headers=None, method="GET"):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        try:
            conn.putrequest(method, path, skip_host=False, skip_accept_encoding=True)
            for key, value in (headers or {}).items():
                conn.putheader(key, value)
            conn.endheaders()
            response = conn.getresponse()
            body = response.read()
            return response.status, dict(response.getheaders()), body
        finally:
            conn.close()

    # -- whole file ------------------------------------------------------
    def test_full_request(self):
        status, headers, body = self.request(f"/video/{self.vid}")
        self.assertEqual(status, 200)
        self.assertEqual(int(headers["Content-Length"]), self.size)
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(body, self.payload)

    def test_head_has_no_body(self):
        status, headers, body = self.request(f"/video/{self.vid}", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(int(headers["Content-Length"]), self.size)
        self.assertEqual(body, b"")

    # -- partial content --------------------------------------------------
    def test_closed_range_returns_exact_bytes(self):
        status, headers, body = self.request(
            f"/video/{self.vid}", {"Range": "bytes=100-199"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["Content-Range"], f"bytes 100-199/{self.size}")
        self.assertEqual(int(headers["Content-Length"]), 100)
        self.assertEqual(body, self.payload[100:200])

    def test_open_ended_range(self):
        start = self.size - 300
        status, headers, body = self.request(
            f"/video/{self.vid}", {"Range": f"bytes={start}-"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["Content-Range"],
                         f"bytes {start}-{self.size - 1}/{self.size}")
        self.assertEqual(body, self.payload[start:])

    def test_suffix_range(self):
        status, headers, body = self.request(
            f"/video/{self.vid}", {"Range": "bytes=-64"})
        self.assertEqual(status, 206)
        self.assertEqual(len(body), 64)
        self.assertEqual(body, self.payload[-64:])

    def test_single_byte_range(self):
        status, _headers, body = self.request(
            f"/video/{self.vid}", {"Range": "bytes=7-7"})
        self.assertEqual(status, 206)
        self.assertEqual(body, self.payload[7:8])

    def test_seek_pattern_matches_source(self):
        """A player seeking repeatedly must get byte-accurate windows."""
        for start in (0, 1024, self.size // 2, self.size - 1024):
            end = min(start + 511, self.size - 1)
            status, headers, body = self.request(
                f"/video/{self.vid}", {"Range": f"bytes={start}-{end}"})
            self.assertEqual(status, 206, f"start={start}")
            self.assertEqual(body, self.payload[start:end + 1], f"start={start}")

    # -- errors ------------------------------------------------------------
    def test_unsatisfiable_returns_416_with_total_size(self):
        status, headers, body = self.request(
            f"/video/{self.vid}", {"Range": f"bytes={self.size}-"})
        self.assertEqual(status, 416)
        self.assertEqual(headers["Content-Range"], f"bytes */{self.size}")
        self.assertEqual(body, b"")

    def test_reversed_range_is_416(self):
        status, _headers, _body = self.request(
            f"/video/{self.vid}", {"Range": "bytes=500-100"})
        self.assertEqual(status, 416)

    def test_malformed_range_serves_whole_file(self):
        status, _headers, body = self.request(
            f"/video/{self.vid}", {"Range": "bytes=notanumber"})
        self.assertEqual(status, 200)
        self.assertEqual(len(body), self.size)

    def test_multi_range_serves_whole_file(self):
        status, _headers, body = self.request(
            f"/video/{self.vid}", {"Range": "bytes=0-9,20-29"})
        self.assertEqual(status, 200)
        self.assertEqual(len(body), self.size)

    # -- path safety --------------------------------------------------------
    def test_traversal_in_video_path(self):
        for path in [
            "/video/../../../etc/passwd",
            "/video/..%2f..%2f..%2fetc%2fpasswd",
            "/video/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
            "/video/....//....//etc/passwd",
            "/video/" + "../" * 12 + "etc/passwd",
        ]:
            status, _headers, _body = self.request(path)
            self.assertEqual(status, 404, path)

    def test_unknown_id(self):
        status, _headers, _body = self.request("/video/deadbeefcafe")
        self.assertEqual(status, 404)

    def test_non_hex_id(self):
        status, _headers, _body = self.request("/video/not-a-valid-id")
        self.assertEqual(status, 404)

    def test_static_whitelist_only(self):
        for path in ["/static/app.js", "/static/app.css", "/static/nav.js"]:
            status, _headers, _body = self.request(path)
            self.assertEqual(status, 200, path)
        for path in ["/static/../stream_server/config.py",
                     "/static/index.html",
                     "/static/%2e%2e%2fconfig.ini"]:
            status, _headers, _body = self.request(path)
            self.assertEqual(status, 404, path)

    def test_subtitle_path_requires_known_track(self):
        status, _headers, _body = self.request(f"/sub/{self.vid}/..%2f..%2fconfig.ini.vtt")
        self.assertEqual(status, 404)

    def test_poster_name_is_validated(self):
        for path in ["/poster/../../etc/passwd", "/poster/evil.png", "/poster/.hidden.jpg"]:
            status, _headers, _body = self.request(path)
            self.assertEqual(status, 404, path)

    def test_disallowed_method(self):
        status, _headers, _body = self.request("/api/library", method="DELETE")
        self.assertIn(status, (405, 501))

    def test_api_library_shape(self):
        import json
        status, _headers, body = self.request("/api/library")
        self.assertEqual(status, 200)
        data = json.loads(body)
        for key in ("series", "movies", "unsorted", "counts", "continue"):
            self.assertIn(key, data)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is needed to generate a test clip")
class TestSafePath(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-safe-"))
        self.cfg = write_config(self.root)
        self.lib = Library(self.cfg, resolver=None)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_outside_path_rejected(self):
        self.assertIsNone(self.lib.safe_path("/etc/passwd"))
        self.assertIsNone(self.lib.safe_path(str(self.root / "config.ini")))

    def test_inside_path_accepted(self):
        target = self.cfg.library_root / "a.mp4"
        target.write_bytes(b"x")
        self.assertIsNotNone(self.lib.safe_path(str(target)))

    def test_traversal_string_rejected(self):
        sneaky = str(self.cfg.library_root / ".." / ".." / "etc" / "passwd")
        self.assertIsNone(self.lib.safe_path(sneaky))

    def test_symlink_escape_rejected(self):
        link = self.cfg.library_root / "escape.mp4"
        try:
            link.symlink_to("/etc/passwd")
        except OSError:
            self.skipTest("cannot create symlinks here")
        self.assertIsNone(self.lib.safe_path(str(link)))

    def test_symlinked_videos_are_not_indexed(self):
        real = self.root / "outside.mp4"
        generate_video(real, seconds=1)
        link = self.cfg.library_root / "linked.mp4"
        try:
            link.symlink_to(real)
        except OSError:
            self.skipTest("cannot create symlinks here")
        self.lib.scan(resolve_online=False)
        self.assertEqual(len(self.lib.all_items()), 0)


if __name__ == "__main__":
    unittest.main()
