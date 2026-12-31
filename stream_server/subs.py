"""Subtitle discovery, extraction and WebVTT conversion.

Order of preference:
  1. A .srt / .vtt / .ass sitting beside the video.
  2. An embedded text subtitle track, extracted with ffmpeg.
  3. subliminal, if installed and enabled.

Bitmap subtitles (PGS, VobSub) would need OCR; they are reported as skipped
rather than treated as a failure.

IMPORTANT: extraction always runs BEFORE any deletion is considered, so a
source file is never removed while it is still the only copy of its subtitles.
"""

import logging
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

from . import media
from .media import (BITMAP_SUB_CODECS, TEXT_SUB_CODECS, MediaError, MediaInfo,
                    Stream)

log = logging.getLogger("subs")

SIDECAR_EXTS = (".srt", ".vtt", ".ass", ".ssa")

# Three-letter and two-letter codes we treat as English.
_ENGLISH = {"eng", "en", "english", "", "und"}

_TS_RE = re.compile(
    r"(?P<h>\d{1,3}):(?P<m>\d{2}):(?P<s>\d{2})[,.](?P<ms>\d{1,3})")


def _vtt_timestamp(match):
    return (f"{int(match.group('h')):02d}:{match.group('m')}:{match.group('s')}"
            f".{match.group('ms').ljust(3, '0')}")


def srt_to_vtt(text):
    """Convert SubRip text to WebVTT without shelling out to ffmpeg."""
    # Strip a UTF-8 BOM, which breaks the WEBVTT magic if left in place.
    text = text.lstrip("\ufeff")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.split("\n"):
        if "-->" in line:
            line = _TS_RE.sub(_vtt_timestamp, line)
            # WebVTT wants no stray cue settings from odd SRT writers.
            line = line.replace(",", ".")
        else:
            # A bare integer on its own line is an SRT cue number; WebVTT
            # tolerates it as a cue identifier, so it is kept.
            pass
        lines.append(line)
    body = "\n".join(lines).strip("\n")
    return "WEBVTT\n\n" + body + "\n"


def read_text_file(path):
    """Read a subtitle file, coping with the encodings these files use."""
    raw = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def find_sidecars(video_path):
    """Subtitle files beside the video whose stem matches it."""
    video_path = Path(video_path)
    stem = video_path.stem.lower()
    found = []
    try:
        entries = list(video_path.parent.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.is_file() or entry.suffix.lower() not in SIDECAR_EXTS:
            continue
        name = entry.stem.lower()
        # Accept "video.srt", "video.en.srt", "video.eng.forced.srt"
        if name == stem or name.startswith(stem + "."):
            suffix_tags = name[len(stem):].strip(".").split(".") if name != stem else []
            language = next((t for t in suffix_tags if len(t) in (2, 3) and t.isalpha()), "")
            found.append({
                "path": str(entry),
                "language": language or "und",
                "forced": "forced" in suffix_tags,
                "sdh": "sdh" in suffix_tags or "cc" in suffix_tags,
            })
    return found


def classify_embedded(info):
    """Split embedded subtitle streams into extractable and skipped."""
    text, skipped = [], []
    for stream in info.subtitles:
        entry = {
            "type_index": stream.type_index,
            "codec": stream.codec,
            "language": stream.language or "und",
            "title": stream.title,
        }
        if stream.codec in TEXT_SUB_CODECS:
            text.append(entry)
        else:
            entry["reason"] = ("bitmap subtitles need OCR"
                               if stream.codec in BITMAP_SUB_CODECS
                               else f"unsupported subtitle codec {stream.codec}")
            skipped.append(entry)
    return text, skipped


def extract_embedded(src, type_index, dest_vtt, cfg, timeout=600):
    """Extract one embedded text track straight to WebVTT."""
    dest_vtt = Path(dest_vtt)
    dest_vtt.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_vtt.with_suffix(".vtt.tmp")
    cmd = [
        cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src), "-map", f"0:s:{type_index}",
        "-c:s", "webvtt", "-f", "webvtt", str(tmp),
    ]
    media.run(cmd, timeout=timeout, nice_level=cfg.nice)
    if tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise MediaError("extracted subtitle track was empty")
    os.replace(tmp, dest_vtt)
    return dest_vtt


def convert_sidecar(src, dest_vtt, cfg):
    """Convert a sidecar subtitle file to WebVTT."""
    src = Path(src)
    dest_vtt = Path(dest_vtt)
    dest_vtt.parent.mkdir(parents=True, exist_ok=True)
    suffix = src.suffix.lower()
    if suffix == ".vtt":
        shutil.copyfile(src, dest_vtt)
        return dest_vtt
    if suffix == ".srt":
        dest_vtt.write_text(srt_to_vtt(read_text_file(src)), encoding="utf-8")
        return dest_vtt
    # .ass / .ssa carry styling that only ffmpeg understands.
    tmp = dest_vtt.with_suffix(".vtt.tmp")
    media.run([
        cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src), "-c:s", "webvtt", "-f", "webvtt", str(tmp),
    ], timeout=300, nice_level=cfg.nice)
    os.replace(tmp, dest_vtt)
    return dest_vtt


def subliminal_available(cfg):
    """Whether the subliminal CLI can be used at all.

    The Debian package was removed from testing in 2025, so on trixie this may
    legitimately be absent.  The feature then self-disables.
    """
    if cfg.subliminal_mode == "off":
        return None
    for candidate in (
        shutil.which("subliminal"),
        str(Path(cfg.state_dir) / "venv" / "bin" / "subliminal"),
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def download_with_subliminal(video_path, cfg, timeout=180):
    """Ask subliminal for a subtitle.  Returns a path or None."""
    binary = subliminal_available(cfg)
    if not binary:
        return None
    language = cfg.subtitle_language or "eng"
    cmd = [binary, "--opensubtitles-no-auth", "download", "-l", language, str(video_path)]
    try:
        proc = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.info("subliminal failed for %s: %s", Path(video_path).name, exc)
        return None
    if proc.returncode != 0:
        # Older/newer CLIs differ on flags; retry without the auth switch.
        try:
            proc = subprocess.run(
                [binary, "download", "-l", language, str(video_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
    if proc.returncode != 0:
        log.info("subliminal found nothing for %s", Path(video_path).name)
        return None
    for sidecar in find_sidecars(video_path):
        if sidecar["language"].lower() in _ENGLISH or sidecar["language"][:2] == language[:2]:
            return sidecar["path"]
    return None


def collect(video_path, info, dest_dir, slug, cfg, allow_download=True):
    """Save every available subtitle for a video as WebVTT.

    Returns (tracks, skipped).  Each track is a dict with id, label, language
    and the on-disk vtt filename.  Called before any deletion decision.
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    tracks = []
    counter = 0

    for sidecar in find_sidecars(video_path):
        counter += 1
        name = f"{slug}.ext{counter}.vtt"
        try:
            convert_sidecar(sidecar["path"], dest_dir / name, cfg)
        except (OSError, MediaError) as exc:
            log.warning("sidecar %s could not be converted: %s", sidecar["path"], exc)
            continue
        label = sidecar["language"].upper() if sidecar["language"] != "und" else "External"
        if sidecar["forced"]:
            label += " (forced)"
        tracks.append({
            "id": f"ext{counter}", "label": label,
            "language": sidecar["language"], "file": name, "origin": "external",
        })

    text_streams, skipped = classify_embedded(info)
    for stream in text_streams:
        counter += 1
        name = f"{slug}.emb{stream['type_index']}.vtt"
        try:
            extract_embedded(video_path, stream["type_index"], dest_dir / name, cfg)
        except (OSError, MediaError) as exc:
            log.warning("embedded track %s of %s failed: %s",
                        stream["type_index"], Path(video_path).name, exc)
            skipped.append(dict(stream, reason=str(exc)))
            continue
        label = stream["language"].upper() if stream["language"] != "und" else "Embedded"
        if stream["title"]:
            label = f"{label} - {stream['title']}"[:48]
        tracks.append({
            "id": f"emb{stream['type_index']}", "label": label,
            "language": stream["language"], "file": name, "origin": "embedded",
        })

    has_english = any(
        t["language"].lower() in _ENGLISH
        or t["language"][:2].lower() == (cfg.subtitle_language or "eng")[:2]
        for t in tracks
    )
    if allow_download and not has_english and subliminal_available(cfg):
        downloaded = download_with_subliminal(video_path, cfg)
        if downloaded:
            counter += 1
            name = f"{slug}.dl{counter}.vtt"
            try:
                convert_sidecar(downloaded, dest_dir / name, cfg)
                tracks.append({
                    "id": f"dl{counter}", "label": "English (downloaded)",
                    "language": cfg.subtitle_language, "file": name,
                    "origin": "subliminal",
                })
            except (OSError, MediaError) as exc:
                log.warning("downloaded subtitle unusable: %s", exc)

    return tracks, skipped


class Service:
    """On-demand subtitle collection, independent of the processing queue.

    Pressing "Subtitles" used to enqueue a job behind the single pipeline
    worker, so it could sit behind a whole episode remux.  This runs the work
    on its own small pool and lets the request wait a few seconds for it, so
    the common cases - a .srt beside the video, or an embedded text track -
    come back in the very same response.  Only a subliminal download, which is
    network-bound and may find nothing, is left to finish in the background.
    """

    def __init__(self, cfg, lib, workers=2):
        self.cfg = cfg
        self.lib = lib
        self._guard = threading.Lock()
        self._jobs = {}
        self._slots = threading.BoundedSemaphore(workers)

    # -- public ------------------------------------------------------------
    def ensure(self, vid, wait=8.0, allow_download=False):
        """Return {tracks, skipped, pending} or None if the id is unknown."""
        record = self.lib.get(vid)
        if not record:
            return None

        tracks = record.get("subtitles")
        if tracks:
            return self._result(tracks, record, pending=False)
        if record.get("subs_checked") and not allow_download:
            return self._result([], record, pending=False)
        if allow_download and record.get("subs_download_tried"):
            return self._result([], record, pending=False)

        event = self._start(vid, allow_download)
        if event is None:
            return self._result([], record, pending=False)

        finished = event.wait(max(0.0, wait))
        record = self.lib.get(vid) or {}
        return self._result(record.get("subtitles") or [], record,
                            pending=not finished)

    def prefetch(self, vid):
        """Start local collection without waiting - used when a player opens."""
        record = self.lib.get(vid)
        if not record or record.get("subtitles") or record.get("subs_checked"):
            return False
        return self._start(vid, False) is not None

    @staticmethod
    def _result(tracks, record, pending):
        return {
            "tracks": list(tracks or []),
            "skipped": list(record.get("subtitles_skipped") or []),
            "pending": bool(pending),
        }

    # -- internals ----------------------------------------------------------
    def _start(self, vid, allow_download):
        with self._guard:
            existing = self._jobs.get(vid)
            if existing is not None:
                return existing
            record = self.lib.get(vid) or {}
            path = self.lib.safe_path(record.get("path"))
            if path is None or not path.is_file():
                return None
            event = threading.Event()
            self._jobs[vid] = event
            threading.Thread(
                target=self._run, args=(vid, path, allow_download, event),
                name=f"subs-{vid}", daemon=True,
            ).start()
            return event

    def _run(self, vid, path, allow_download, event):
        try:
            with self._slots:
                info = self._info_for(path)
                tracks, skipped = collect(
                    path, info, self.cfg.subtitle_dir, vid, self.cfg,
                    allow_download=allow_download,
                )
                fields = {
                    "subtitles": tracks,
                    "subtitles_skipped": skipped,
                    "subs_checked": True,
                }
                if allow_download:
                    fields["subs_download_tried"] = True
                self.lib.put(vid, fields)
                log.info("subtitles for %s: %d track(s)%s",
                         path.name, len(tracks),
                         " (with download)" if allow_download else "")
        except Exception:                 # noqa: BLE001 - never kill the thread
            log.exception("on-demand subtitle collection failed for %s", path)
            self.lib.put(vid, subs_checked=True)
        finally:
            event.set()
            with self._guard:
                self._jobs.pop(vid, None)

    def _info_for(self, path):
        """Rebuild just enough MediaInfo from the probe cache to avoid a
        second ffprobe on a file we have already inspected."""
        probe = self.lib.probe_cached(path) or {}
        streams = []
        for entry in probe.get("subs") or []:
            index = int(entry.get("i") or 0)
            streams.append(Stream(
                index=index, kind="subtitle", codec=entry.get("codec", ""),
                language=entry.get("lang", ""), title=entry.get("title", ""),
                type_index=index,
            ))
        return MediaInfo(path=str(path), duration=probe.get("duration", 0),
                         streams=streams)
