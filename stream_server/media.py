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


def audio_needs_conversion(stream):
    """True unless the track is already stereo-or-mono AAC."""
    if stream is None:
        return False
    return not (stream.codec == "aac" and 0 < stream.channels <= 2)


def build_remux_command(src, dst, info, cfg):
    """MP4 remux: copy video always, normalise audio to stereo AAC."""
    audio = info.audio[0] if info.audio else None
    cmd = [
        cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src),
        "-map", "0:v:0",
    ]
    if audio is not None:
        cmd += ["-map", f"0:a:{audio.type_index}"]
    cmd += ["-sn", "-dn", "-map_chapters", "-1", "-c:v", "copy"]

    codec = info.video_codec
    if codec == "hevc":
        cmd += ["-tag:v", "hvc1"]
    elif codec == "av1":
        cmd += ["-tag:v", "av01"]

    if audio is not None:
        if audio_needs_conversion(audio):
            cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "128k"]
        else:
            cmd += ["-c:a", "copy"]
    cmd += [
        "-movflags", "+faststart",
        "-threads", str(cfg.threads),
        # The output is written to a .part file first, so the container cannot
        # be inferred from the extension and has to be stated.
        "-f", "mp4",
        str(dst),
    ]
    return cmd


def build_audio_shift_command(src, dst, delay_ms, info, cfg):
    """Shift audio by delay_ms, copying the video stream untouched.

    Positive delay pushes audio later (adelay); negative pulls it earlier
    (atrim).  Audio is re-encoded because container-level -itsoffset leaves
    gaps that players handle inconsistently; the video stream is still copied.
    """
    audio = info.audio[0] if info.audio else None
    if audio is None:
        raise MediaError("cannot shift audio: file has no audio stream")

    delay_ms = int(delay_ms)
    if delay_ms >= 0:
        audio_filter = f"adelay={delay_ms}:all=1"
    else:
        seconds = abs(delay_ms) / 1000.0
        audio_filter = f"atrim=start={seconds:.3f},asetpts=PTS-STARTPTS"

    cmd = [
        cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src),
        "-map", "0:v:0", "-map", f"0:a:{audio.type_index}",
        "-sn", "-dn", "-map_chapters", "-1",
        "-c:v", "copy",
        "-af", audio_filter,
        "-c:a", "aac", "-ac", "2", "-b:a", "128k",
    ]
    video_codec = info.video_codec
    if video_codec == "hevc":
        cmd += ["-tag:v", "hvc1"]
    elif video_codec == "av1":
        cmd += ["-tag:v", "av01"]
    cmd += ["-movflags", "+faststart", "-threads", str(cfg.threads),
            "-f", "mp4", str(dst)]
    return cmd


def verify_output(src_info, dst_path, cfg, tolerance=0.02, min_abs=2.0):
    """Check a produced file against its source.

    Returns (ok, reason).  Requires: file exists and is non-empty, a video
    stream, an audio stream if the source had one, and a duration within
    tolerance of the source.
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
