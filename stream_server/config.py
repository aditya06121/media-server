"""Configuration loading.

Values come from an ini file; anything missing falls back to DEFAULTS so a
half-written config.ini still boots.  Paths are expanded but NOT created here -
install.sh and the pipeline own directory creation.
"""

import configparser
import os
from pathlib import Path

DEFAULTS = {
    "server": {
        "host": "0.0.0.0",
        "port": "8000",
        "max_streams": "4",
        "max_threads": "24",
    },
    "paths": {
        "download_root": "~/media/series",
        "library_root": "~/media/series/processed",
        "state_dir": "~/.local/share/stream-server",
        "cache_dir": "~/.cache/stream-server",
    },
    "qbittorrent": {
        "enabled": "true",
        "url": "http://localhost:8080",
        "username": "admin",
        "password_file": "~/.qbt-pass",
        "poll_interval": "30",
    },
    "processing": {
        "dry_run": "false",
        "delete_orphans": "true",
        "min_free_bytes": str(512 * 1024 * 1024),
        "size_headroom": "1.15",
        "ffmpeg": "ffmpeg",
        "ffprobe": "ffprobe",
        "nice": "19",
        "threads": "2",
        "min_video_bytes": str(50 * 1024 * 1024),
        "quiet_seconds": "120",
        "flag_codecs": (
            # Not hevc: Chromium has played it in <video> since M107 wherever
            # the platform decodes it, which covers Apple silicon and the Fire
            # TV hardware this runs on.  Not vp9 either - it is Google's own
            # codec and Chromium decodes it in software everywhere.  av1 stays
            # for now: a stick without AV1 silicon would be decoding 1080p on
            # the CPU, which is not playing so much as struggling.
            "av1, vc1, "
            # MPEG-4 Part 2 (XviD/DivX) muxes into MP4 perfectly legally and
            # then decodes in no modern browser, so it has to be flagged or it
            # looks ready and silently fails.
            "mpeg4, msmpeg4v1, msmpeg4v2, msmpeg4v3, "
            "mpeg1video, mpeg2video, h263, flv1, svq3, rv40, wmv1, wmv2, wmv3, "
            "dvvideo, theora"
        ),
    },
    "metadata": {
        "posters": "true",
        "tmdb_api_key": "",
        "tmdb_api_key_file": "~/.tmdb-key",
        "subliminal": "auto",
        "subtitle_language": "en",
        "subtitle_languages": "en, hi, es, fr, de, pt-BR",
        "subtitle_providers": "",
        "auto_subtitles": "true",
        "auto_subtitle_attempts": "3",
    },
    "audio_delay": {
        "max_variants": "2",
        "variant_ttl_days": "7",
    },
}

_TRUE = {"1", "true", "yes", "on"}


def _expand(value: str) -> Path:
    return Path(os.path.expanduser(os.path.expandvars(value))).resolve()


class Config:
    """Typed access to the ini file.  Attribute names mirror the ini keys."""

    def __init__(self, path=None):
        self.path = Path(path).expanduser() if path else None
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_dict(DEFAULTS)
        self.loaded_from = None
        if self.path and self.path.is_file():
            parser.read(self.path, encoding="utf-8")
            self.loaded_from = str(self.path)
        self._p = parser

        # [server]
        self.host = self._str("server", "host")
        self.port = self._int("server", "port")
        self.max_streams = max(1, self._int("server", "max_streams"))
        self.max_threads = max(4, self._int("server", "max_threads"))

        # [paths]
        self.download_root = _expand(self._str("paths", "download_root"))
        self.library_root = _expand(self._str("paths", "library_root"))
        self.state_dir = _expand(self._str("paths", "state_dir"))
        self.cache_dir = _expand(self._str("paths", "cache_dir"))

        # [qbittorrent]
        self.qbt_enabled = self._bool("qbittorrent", "enabled")
        self.qbt_url = self._str("qbittorrent", "url").rstrip("/")
        self.qbt_username = self._str("qbittorrent", "username")
        self.qbt_password_file = Path(
            os.path.expanduser(self._str("qbittorrent", "password_file"))
        )
        self.poll_interval = max(5, self._int("qbittorrent", "poll_interval"))

        # [processing]
        self.dry_run = self._bool("processing", "dry_run")
        self.delete_orphans = self._bool("processing", "delete_orphans")
        self.min_free_bytes = self._int("processing", "min_free_bytes")
        self.size_headroom = self._float("processing", "size_headroom")
        self.ffmpeg = self._str("processing", "ffmpeg")
        self.ffprobe = self._str("processing", "ffprobe")
        self.nice = max(0, min(19, self._int("processing", "nice")))
        self.threads = max(1, self._int("processing", "threads"))
        self.min_video_bytes = self._int("processing", "min_video_bytes")
        self.quiet_seconds = max(0, self._int("processing", "quiet_seconds"))
        self.flag_codecs = {
            c.strip().lower()
            for c in self._str("processing", "flag_codecs").split(",")
            if c.strip()
        }

        # [metadata]
        self.posters = self._bool("metadata", "posters")
        self._tmdb_api_key_inline = self._str("metadata", "tmdb_api_key").strip()
        self.tmdb_api_key_file = Path(
            os.path.expanduser(self._str("metadata", "tmdb_api_key_file"))
        )
        self.subliminal_mode = self._str("metadata", "subliminal").strip().lower()
        self.subtitle_language = self._str("metadata", "subtitle_language").strip() or "en"
        self.subtitle_languages = self._list("metadata", "subtitle_languages")
        if self.subtitle_language not in self.subtitle_languages:
            self.subtitle_languages.insert(0, self.subtitle_language)
        # Empty means "whatever subliminal uses by default".
        self.subtitle_providers = self._list("metadata", "subtitle_providers")
        self.auto_subtitles = self._bool("metadata", "auto_subtitles")
        self.auto_subtitle_attempts = max(
            1, self._int("metadata", "auto_subtitle_attempts"))

        # [audio_delay]
        self.max_variants = max(1, self._int("audio_delay", "max_variants"))
        self.variant_ttl_days = max(1, self._int("audio_delay", "variant_ttl_days"))

    # -- derived paths ----------------------------------------------------
    @property
    def poster_dir(self) -> Path:
        return self.cache_dir / "posters"

    @property
    def subtitle_dir(self) -> Path:
        return self.cache_dir / "subtitles"

    @property
    def variant_dir(self) -> Path:
        return self.library_root / ".variants"

    @property
    def single_root(self):
        """True when finished files are written into the download folder.

        Setting library_root to the download folder is supported on purpose -
        it is how you keep one copy in one place - but it means a produced
        file sits where sources are looked for, so the index and the pipeline
        both have to stop treating "source" and "output" as separate places.
        """
        try:
            return (os.path.realpath(self.library_root)
                    == os.path.realpath(self.download_root))
        except OSError:
            return str(self.library_root) == str(self.download_root)

    @property
    def media_roots(self):
        """Every directory a video may legitimately be served from."""
        return (self.library_root, self.download_root, self.variant_dir)

    def ensure_dirs(self):
        for d in (
            self.library_root,
            self.state_dir,
            self.cache_dir,
            self.poster_dir,
            self.subtitle_dir,
            self.variant_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    @property
    def tmdb_api_key(self) -> str:
        """The TMDB key, from its own file unless the ini names one inline.

        A key is a credential, so its default home is a file outside the
        checkout, the same arrangement as the qBittorrent password. That
        keeps it out of git, and - the point of it - means it survives a
        pull, a re-clone or a rerun of install.sh: written once, never
        configured again.

        Read at call time, so dropping the file in needs no restart, and
        never logged.
        """
        if self._tmdb_api_key_inline:
            return self._tmdb_api_key_inline
        try:
            return self.tmdb_api_key_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def read_qbt_password(self) -> str:
        """Read the password at call time.  Never cached, never logged."""
        try:
            return self.qbt_password_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    # -- helpers ----------------------------------------------------------
    def _str(self, section, key):
        return self._p.get(section, key, fallback=DEFAULTS[section][key])

    def _int(self, section, key):
        try:
            return int(float(self._str(section, key)))
        except (TypeError, ValueError):
            return int(float(DEFAULTS[section][key]))

    def _float(self, section, key):
        try:
            return float(self._str(section, key))
        except (TypeError, ValueError):
            return float(DEFAULTS[section][key])

    def _bool(self, section, key):
        return self._str(section, key).strip().lower() in _TRUE

    def _list(self, section, key):
        raw = self._str(section, key)
        seen = []
        for item in raw.replace("\n", ",").split(","):
            item = item.strip()
            if item and item not in seen:
                seen.append(item)
        return seen
