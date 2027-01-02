"""Poster lookups: where the TMDB key comes from, and what a miss means.

Nothing here touches the network; the point is the bookkeeping around a
lookup, which is what decides whether a poster ever turns up.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server.config import Config
from stream_server.posters import Resolver

from .fixtures import write_config


class TmdbKeySourceCase(unittest.TestCase):
    """The key lives in a file of its own so it survives a pull or a
    re-clone: configuring it a second time is the thing to avoid."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-key-"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_no_file_and_no_inline_key_is_simply_empty(self):
        cfg = write_config(self.root)
        self.assertEqual(cfg.tmdb_api_key, "")

    def test_the_key_is_read_from_its_file(self):
        cfg = write_config(self.root)
        cfg.tmdb_api_key_file.write_text("0123456789abcdef\n")
        self.assertEqual(cfg.tmdb_api_key, "0123456789abcdef")

    def test_the_file_is_read_again_each_time(self):
        """Dropping the key in place should not need a restart."""
        cfg = write_config(self.root)
        self.assertEqual(cfg.tmdb_api_key, "")
        cfg.tmdb_api_key_file.write_text("laterkey")
        self.assertEqual(cfg.tmdb_api_key, "laterkey")

    def test_an_inline_key_in_the_ini_still_wins(self):
        cfg = write_config(self.root,
                           metadata={"tmdb_api_key": "inline-one"})
        cfg.tmdb_api_key_file.write_text("from-the-file")
        self.assertEqual(cfg.tmdb_api_key, "inline-one")


class KeylessMovieLookupCase(unittest.TestCase):
    """A movie lookup with no key never reaches TMDB, so it must not be
    remembered as a miss: that would hold the title back for the whole
    cooldown after a key arrives, which is when somebody is watching."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-poster-"))
        self.cfg = write_config(self.root, metadata={"posters": "true"})
        self.resolver = Resolver(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_nothing_is_cached_when_there_is_no_key(self):
        self.assertIsNone(
            self.resolver.resolve("movie", "Your Name", year=2016))
        cached = self.resolver.cache.snapshot().get("movie") or {}
        self.assertEqual(cached, {},
                         "a lookup that never happened was cached as a miss")

    def test_the_title_is_still_open_once_a_key_appears(self):
        self.resolver.resolve("movie", "Your Name", year=2016)
        self.cfg.tmdb_api_key_file.write_text("a-key-at-last")
        # With a key the resolver will try the network; all that matters here
        # is that the earlier attempt left nothing standing in its way.
        self.assertIsNone(
            self.resolver._cached("movie", "your name 2016"))


if __name__ == "__main__":
    unittest.main()
