"""ffprobe / ffmpeg wrappers.

Rules enforced here:
  * The video stream is NEVER re-encoded.  Every command uses -c:v copy.
  * HEVC into MP4 is tagged hvc1, not the ffmpeg default hev1, which many
    players refuse outright even when the hardware can decode it.
  * Children run at low CPU and IO priority so playback is never starved.
"""

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field

log = logging.getLogger("media")

# Video codecs that are remuxed and served but flagged in the UI.  The real
# answer for a given device comes from /selftest.
DEFAULT_FLAG_CODECS = {"hevc", "av1", "vp9", "vc1", "mpeg2video", "wmv3"}

# Subtitle codecs that carry text and can become WebVTT.
TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text", "eia_608", "subviewer"}
# Bitmap subtitles would need OCR; they are skipped, not failed.
BITMAP_SUB_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvbsub"}


class MediaError(Exception):
    pass


@dataclass
class Stream:
    index: int
    kind: str
    codec: str
    language: str = ""
    title: str = ""
    channels: int = 0
    width: int = 0
    height: int = 0
    type_index: int = 0     # index within streams of the same kind


@dataclass
class MediaInfo:
    path: str = ""
    duration: float = 0.0
    size: int = 0
    container: str = ""
    streams: list = field(default_factory=list)
    tags: dict = field(default_factory=dict)

    @property
    def video(self):
        for stream in self.streams:
            if stream.kind == "video":
                return stream
        return None

    @property
    def audio(self):
        return [s for s in self.streams if s.kind == "audio"]

    @property
    def subtitles(self):
        return [s for s in self.streams if s.kind == "subtitle"]

    @property
    def video_codec(self):
        stream = self.video
        return stream.codec if stream else ""

    def has_video(self):
        return self.video is not None

    def has_audio(self):
        return bool(self.audio)


def _priority_prefix(nice_level):
    """nice + ionice wrappers, if available."""
    prefix = []
    if shutil.which("nice"):
        prefix += ["nice", "-n", str(nice_level)]
    if shutil.which("ionice"):
        # class 3 = idle
        prefix += ["ionice", "-c3"]
    return prefix


def run(cmd, timeout=None, nice_level=None, check=True):
    """Run a subprocess with no stdin and captured output."""
    full = list(cmd)
    if nice_level is not None:
        full = _priority_prefix(nice_level) + full
    log.debug("exec: %s", " ".join(full))
    try:
        proc = subprocess.run(
            full,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise MediaError(f"missing executable: {full[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"timed out after {timeout}s: {full[0]}") from exc
    if check and proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-6:]
        raise MediaError(f"{full[0]} exited {proc.returncode}: " + " | ".join(tail))
    return proc


def probe(path, ffprobe="ffprobe", timeout=120):
    """Full stream listing for a media file."""
    proc = run([
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ], timeout=timeout)
    try:
        raw = json.loads(proc.stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise MediaError(f"ffprobe returned invalid JSON for {path}") from exc

    fmt = raw.get("format") or {}
    info = MediaInfo(path=str(path), container=fmt.get("format_name", ""))
    try:
        info.duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        info.duration = 0.0
    try:
        info.size = int(fmt.get("size") or 0)
    except (TypeError, ValueError):
        info.size = 0
    info.tags = {str(k).lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}

    counters = {}
    for raw_stream in raw.get("streams") or []:
        kind = raw_stream.get("codec_type", "")
        type_index = counters.get(kind, 0)
        counters[kind] = type_index + 1
        tags = {str(k).lower(): str(v) for k, v in (raw_stream.get("tags") or {}).items()}
        info.streams.append(Stream(
            index=int(raw_stream.get("index", 0)),
            kind=kind,
            codec=(raw_stream.get("codec_name") or "").lower(),
            language=tags.get("language", ""),
            title=tags.get("title", ""),
            channels=int(raw_stream.get("channels") or 0),
            width=int(raw_stream.get("width") or 0),
            height=int(raw_stream.get("height") or 0),
            type_index=type_index,
        ))

    # Some containers report no duration in the format block.
    if info.duration <= 0:
        proc = run([
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=duration", "-of", "csv=p=0", str(path),
        ], timeout=timeout, check=False)
        try:
            info.duration = float(proc.stdout.decode().strip() or 0)
        except ValueError:
            pass
    if not info.size:
        try:
            info.size = os.path.getsize(path)
        except OSError:
            pass
    return info


# Audio a browser decodes by itself.  AC3, E-AC3, DTS and TrueHD are not
# here: Chromium keeps them behind build flags Google does not ship, so they
# arrive as a picture with no sound - which looks like a working file, and is
# the one failure worth spending a rewrite to avoid.
BROWSER_AUDIO_CODECS = frozenset({"aac", "mp3", "flac", "opus", "vorbis"})


def audio_needs_conversion(stream):
    """True unless a browser can decode this track as it stands.

    Channel count is deliberately not part of this.  Chromium decodes
    multichannel AAC and downmixes it to whatever the device has, so forcing
    5.1 down to stereo meant rewriting entire files to no end.
    """
    if stream is None:
        return False
    return stream.codec not in BROWSER_AUDIO_CODECS


def needs_conversion(info):
    """Whether this file has to be rewritten at all.

    The video stream is never re-encoded, so the container alone is no
    reason to write a new file: browsers demux Matroska perfectly well.  The
    only thing that forces the work is audio they cannot decode.
    """
    return any(audio_needs_conversion(stream) for stream in info.audio)


def build_remux_command(src, dst, info, cfg):
    """MP4 remux: copy video always, keep every audio track.

    All audio tracks are carried over, not just the first.  The originals are
    deleted once the output verifies, so a track dropped here is gone for
    good, and the second track is often the one someone actually wants: the
    original language under a dubbed first track, or a commentary.  Each
    track is judged on its own - copied when it is already stereo-or-mono AAC,
    converted to stereo AAC when it is not - so one awkward track does not
    force a re-encode of the others.
    """
    cmd = [
        cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src),
        "-map", "0:v:0",
    ]
    for stream in info.audio:
        cmd += ["-map", f"0:a:{stream.type_index}"]
    cmd += ["-sn", "-dn", "-map_chapters", "-1", "-c:v", "copy"]

    codec = info.video_codec
    if codec == "hevc":
        cmd += ["-tag:v", "hvc1"]
    elif codec == "av1":
        cmd += ["-tag:v", "av01"]

    # Output audio streams are numbered from 0 in the order they were mapped,
    # which is not the same as their index in the source.
    for position, stream in enumerate(info.audio):
        if audio_needs_conversion(stream):
            cmd += [f"-c:a:{position}", "aac",
                    f"-ac:a:{position}", "2",
                    f"-b:a:{position}", "128k"]
        else:
            cmd += [f"-c:a:{position}", "copy"]
    cmd += [
        "-movflags", "+faststart",
        "-threads", str(cfg.threads),
        # The output is written to a .part file first, so the container cannot
        # be inferred from the extension and has to be stated.
        "-f", "mp4",
        str(dst),
    ]
    return cmd


def build_audio_variant_command(src, dst, info, cfg, track=0, delay_ms=0):
    """A copy that plays one chosen audio track, optionally shifted in time.

    The audio track switcher and the audio delay are the same operation here,
    and deliberately share one variant file: they would otherwise both want
    the record's single variant slot and undo each other.

    A browser is supposed to switch audio with HTMLMediaElement.audioTracks,
    which Chromium does not implement - so on a Fire TV, and in Chrome on a
    laptop, muxing every track into the file buys nothing on its own.  What
    does work everywhere is a file whose only audio track is the one that was
    asked for, which is what this builds.  The video stream is copied, so the
    cost is a container rewrite plus at most an audio encode; after a remux
    every track is already stereo AAC, so with no delay this is a pure copy.

    Positive delay pushes audio later (adelay), negative pulls it earlier
    (atrim).  Either forces an audio re-encode, because a filter has to decode
    first; container-level -itsoffset would avoid that but leaves gaps that
    players handle inconsistently.
    """
    if not info.audio:
        raise MediaError("cannot shift audio: file has no audio stream")
    try:
        stream = info.audio[int(track)]
    except (IndexError, ValueError):
        raise MediaError(
            f"audio track {track} does not exist: the file has "
            f"{len(info.audio)}") from None

    delay_ms = int(delay_ms)
    cmd = [
        cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src),
        "-map", "0:v:0", "-map", f"0:a:{stream.type_index}",
        "-sn", "-dn", "-map_chapters", "-1",
        "-c:v", "copy",
    ]
    if delay_ms > 0:
        cmd += ["-af", f"adelay={delay_ms}:all=1"]
    elif delay_ms < 0:
        seconds = abs(delay_ms) / 1000.0
        cmd += ["-af", f"atrim=start={seconds:.3f},asetpts=PTS-STARTPTS"]

    if delay_ms or audio_needs_conversion(stream):
        cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "128k"]
    else:
        cmd += ["-c:a", "copy"]

    video_codec = info.video_codec
    if video_codec == "hevc":
        cmd += ["-tag:v", "hvc1"]
    elif video_codec == "av1":
        cmd += ["-tag:v", "av01"]
    cmd += ["-movflags", "+faststart", "-threads", str(cfg.threads),
            "-f", "mp4", str(dst)]
    return cmd


def verify_output(src_info, dst_path, cfg, tolerance=0.02, min_abs=2.0,
                  expect_audio=None):
    """Check a produced file against its source.

    Returns (ok, reason).  Requires: file exists and is non-empty, a video
    stream, an audio stream if the source had one, and a duration within
    tolerance of the source.

    expect_audio is the number of audio tracks the output must have, for the
    remux that is supposed to carry all of them over.  A variant deliberately
    has one track and leaves it unset.
    """
    try:
        if not os.path.isfile(dst_path) or os.path.getsize(dst_path) == 0:
            return False, "output missing or empty"
    except OSError as exc:
        return False, f"output not readable: {exc}"

    try:
        out = probe(dst_path, cfg.ffprobe)
    except MediaError as exc:
        return False, f"output not probeable: {exc}"

    if not out.has_video():
        return False, "output has no video stream"
    if src_info.has_audio() and not out.has_audio():
        return False, "output lost its audio stream"
    if expect_audio is not None and len(out.audio) < expect_audio:
        return False, (f"output has {len(out.audio)} audio track(s), "
                       f"expected {expect_audio}")
    if src_info.duration > 0:
        allowed = max(min_abs, src_info.duration * tolerance)
        drift = abs(out.duration - src_info.duration)
        if drift > allowed:
            return False, (f"duration drift {drift:.1f}s exceeds {allowed:.1f}s "
                           f"(source {src_info.duration:.1f}s, output {out.duration:.1f}s)")
    elif out.duration <= 0:
        return False, "neither source nor output reports a duration"
    return True, "ok"


def free_bytes(path):
    """Free space on the filesystem holding path (nearest existing parent)."""
    probe_path = os.path.abspath(path)
    while probe_path and not os.path.exists(probe_path):
        parent = os.path.dirname(probe_path)
        if parent == probe_path:
            break
        probe_path = parent
    try:
        stats = os.statvfs(probe_path)
        return stats.f_bavail * stats.f_frsize
    except OSError:
        return 0


def have_space_for(source_size, dest_dir, cfg):
    """Enforce free > source_size * headroom + min_free_bytes."""
    required = int(source_size * cfg.size_headroom) + cfg.min_free_bytes
    available = free_bytes(dest_dir)
    return available >= required, available, required


def human_bytes(value):
    value = float(value or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TiB"
