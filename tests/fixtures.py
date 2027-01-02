"""Shared test helpers: generated videos, test configs and a fake qBittorrent."""

import configparser
import os
import shutil
import subprocess
import threading
from pathlib import Path

from stream_server.config import DEFAULTS, Config
from stream_server.parse import VIDEO_EXTS

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
HAVE_FFMPEG = bool(FFMPEG and FFPROBE)


def write_config(root, **overrides):
    """A Config pointed at a throwaway tree, with test-friendly thresholds."""
    root = Path(root)
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_dict(DEFAULTS)
    parser["paths"]["download_root"] = str(root / "downloads")
    parser["paths"]["library_root"] = str(root / "library")
    parser["paths"]["state_dir"] = str(root / "state")
    parser["paths"]["cache_dir"] = str(root / "cache")
    parser["processing"]["min_video_bytes"] = "0"
    parser["processing"]["quiet_seconds"] = "0"
    parser["processing"]["min_free_bytes"] = "0"
    parser["processing"]["size_headroom"] = "1.0"
    parser["metadata"]["posters"] = "false"
    # Keep the real machine's key file out of the tests.
    parser["metadata"]["tmdb_api_key_file"] = str(root / "tmdb-key")
    parser["metadata"]["subliminal"] = "off"
    parser["qbittorrent"]["enabled"] = "false"
    parser["server"]["port"] = "0"
    for section, values in overrides.items():
        for key, value in values.items():
            parser[section][key] = str(value)
    (root / "downloads").mkdir(parents=True, exist_ok=True)
    path = root / "config.ini"
    with path.open("w", encoding="utf-8") as fh:
        parser.write(fh)
    cfg = Config(path)
    cfg.ensure_dirs()
    return cfg


def settled_videos(root):
    """Every video the pipeline has settled under `root`.

    Not just *.mp4 any more: a file whose audio already plays in a browser is
    moved into the library rather than rewritten, so it keeps the container it
    arrived in.  Tests that care about "what came out" have to ask the same
    question the library asks.
    """
    return sorted(path for path in Path(root).rglob("*")
                  if path.is_file() and path.suffix.lower() in VIDEO_EXTS)


def generate_video(path, seconds=2, vcodec="libx264", acodec="aac",
                   channels=2, size="160x120", with_subtitles=False,
                   audio_tracks=None):
    """A real, tiny, playable file - small enough to make tests fast.

    audio_tracks, when given, is a list of dicts describing several audio
    tracks - {"codec", "channels", "lang", "title"} - each fed by a sine at a
    different frequency so they are distinguishable.  It overrides acodec and
    channels.
    """
    if not HAVE_FFMPEG:
        raise RuntimeError("ffmpeg is required to generate test media")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if audio_tracks:
        return _generate_multi_audio(path, seconds, vcodec, size, audio_tracks)
    cmd = [
        FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc=size={size}:rate=10:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-c:v", vcodec, "-pix_fmt", "yuv420p",
    ]
    if vcodec == "libx264":
        cmd += ["-preset", "ultrafast"]
    elif vcodec == "libx265":
        cmd += ["-preset", "ultrafast", "-x265-params", "log-level=none"]
    cmd += ["-c:a", acodec, "-ac", str(channels), "-shortest", str(path)]
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return path


def _generate_multi_audio(path, seconds, vcodec, size, tracks):
    """A file with several audio tracks, for the audio track switcher."""
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc=size={size}:rate=10:duration={seconds}"]
    for index in range(len(tracks)):
        frequency = 220 + index * 110
        cmd += ["-f", "lavfi",
                "-i", f"sine=frequency={frequency}:duration={seconds}"]
    cmd += ["-map", "0:v:0"]
    for index in range(len(tracks)):
        cmd += ["-map", f"{index + 1}:a:0"]
    cmd += ["-c:v", vcodec, "-pix_fmt", "yuv420p"]
    if vcodec == "libx264":
        cmd += ["-preset", "ultrafast"]
    for index, track in enumerate(tracks):
        cmd += [f"-c:a:{index}", track.get("codec", "aac"),
                f"-ac:a:{index}", str(track.get("channels", 2))]
        if track.get("lang"):
            cmd += [f"-metadata:s:a:{index}", "language=" + track["lang"]]
        if track.get("title"):
            cmd += [f"-metadata:s:a:{index}", "title=" + track["title"]]
    cmd += ["-shortest", str(path)]
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return path


def write_srt(path, cues=3):
    lines = []
    for i in range(1, cues + 1):
        start = f"00:00:{i:02d},000"
        end = f"00:00:{i:02d},900"
        lines.append(f"{i}\n{start} --> {end}\nLine {i}\n")
    Path(path).write_text("\n".join(lines), encoding="utf-8")
    return Path(path)


class FakeQbt:
    """Records destructive calls instead of making them."""

    app_version = "5.0.4"
    api_version = "2.11.2"

    def __init__(self, torrents=None):
        self.torrent_list = list(torrents or [])
        self.deleted = []
        self.login_count = 0

    def versions(self):
        return self.app_version, self.api_version

    def torrents(self, filter_name=None):
        return [dict(t) for t in self.torrent_list]

    def completed_torrents(self):
        return [dict(t) for t in self.torrent_list if t.get("progress", 0) >= 1.0]

    def files(self, torrent_hash):
        return []

    def delete(self, torrent_hash, delete_files=True):
        self.deleted.append((torrent_hash, delete_files))
        return True


def torrent(name, content_path, progress=1.0, torrent_hash=None):
    return {
        "hash": torrent_hash or ("0" * 24 + f"{abs(hash(name)) % 10**16:016d}")[:40],
        "name": name,
        "content_path": str(content_path),
        "save_path": str(Path(content_path).parent),
        "progress": progress,
        "state": "uploading" if progress >= 1.0 else "downloading",
    }


class ServerThread:
    """Runs the real HTTP server on an ephemeral port."""

    def __init__(self, ctx):
        from stream_server.http_server import Server
        self.server = Server(("127.0.0.1", 0), ctx)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.1},
            daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
