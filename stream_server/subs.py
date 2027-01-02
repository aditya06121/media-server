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
import tempfile
import threading
import time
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


_HELP_CACHE = {}
_HELP_LOCK = threading.Lock()

_PROVIDER_RE = re.compile(r"-p,\s*--provider\s*\[([^\]]+)\]")
_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$")


def subliminal_available(cfg):
    """Path to the subliminal CLI, or None.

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


def _help_text(cfg):
    """`subliminal download --help`, read once and cached.

    Flags and the provider list differ between 2.2 (Debian) and 2.8 (PyPI), so
    capabilities are discovered rather than assumed.
    """
    binary = subliminal_available(cfg)
    if not binary:
        return ""
    with _HELP_LOCK:
        if binary in _HELP_CACHE:
            return _HELP_CACHE[binary]
    text = ""
    try:
        proc = subprocess.run(
            [binary, "download", "--help"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
        text = re.sub(r"\s+", " ", proc.stdout.decode("utf-8", "replace"))
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.info("could not read subliminal help: %s", exc)
    with _HELP_LOCK:
        _HELP_CACHE[binary] = text
    return text


def _supports(cfg, flag):
    return flag in _help_text(cfg)


def available_providers(cfg):
    """Providers this build of subliminal actually offers."""
    match = _PROVIDER_RE.search(_help_text(cfg))
    if not match:
        return []
    return [p.strip() for p in match.group(1).split("|")
            if p.strip() and p.strip() != "ALL"]


def valid_language(code):
    return bool(code) and bool(_LANG_RE.match(str(code)))


def download_with_subliminal(video_path, cfg, language=None, providers=None,
                             timeout=240):
    """Ask subliminal for subtitles.  Returns a list of downloaded file paths.

    Files are written to a temporary directory via -d rather than next to the
    video, so the media folders are never littered.
    """
    binary = subliminal_available(cfg)
    if not binary:
        return []
    language = language or cfg.subtitle_language or "en"
    if not valid_language(language):
        log.warning("refusing odd subtitle language %r", language)
        return []

    known = set(available_providers(cfg))
    chosen = [p for p in (providers or cfg.subtitle_providers) if p in known]

    with tempfile.TemporaryDirectory(prefix="ss-subs-") as tmpdir:
        cmd = [binary, "download", "-l", language]
        for provider in chosen:
            cmd += ["-p", provider]
        if _supports(cfg, "--directory"):
            cmd += ["-d", tmpdir]
        # An existing sidecar or embedded track makes subliminal skip the
        # video entirely; an explicit request from the UI must override that.
        if _supports(cfg, "--force"):
            cmd.append("-f")
        cmd.append(str(video_path))

        log.info("subliminal: %s lang=%s providers=%s",
                 Path(video_path).name, language, chosen or "default")
        try:
            proc = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.info("subliminal failed for %s: %s", Path(video_path).name, exc)
            return []

        if proc.returncode != 0:
            tail = proc.stdout.decode("utf-8", "replace").strip().splitlines()[-3:]
            log.info("subliminal exited %s: %s", proc.returncode, " | ".join(tail))

        found = []
        for entry in sorted(Path(tmpdir).iterdir()):
            if entry.is_file() and entry.suffix.lower() in SIDECAR_EXTS:
                # Copy out before the temporary directory disappears.
                keep = Path(cfg.subtitle_dir) / f".incoming-{entry.name}"
                keep.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(entry, keep)
                found.append(keep)

        if not found:
            # Older builds without -d write next to the video instead.
            for sidecar in find_sidecars(video_path):
                path = Path(sidecar["path"])
                if abs(path.stat().st_mtime - time.time()) < timeout + 60:
                    found.append(path)

        if not found:
            log.info("subliminal found nothing for %s", Path(video_path).name)
        return found


def collect(video_path, info, dest_dir, slug, cfg, allow_download=False):
    """Save every available subtitle for a video as WebVTT.

    Local sources only - sidecars and embedded text tracks.  Downloading is
    handled by Service, which needs a language and provider choice.

    Returns (tracks, skipped).  Each track is a dict with id, label, language
    and the on-disk vtt filename.  Called before any deletion decision.

    allow_download is accepted and ignored; it is kept so existing callers do
    not change meaning.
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

    return tracks, skipped


class Service:
    """On-demand subtitle collection, independent of the processing queue.

    Pressing "Subtitles" used to enqueue a job behind the single pipeline
    worker, so it could sit behind a whole episode remux.  This runs the work
    on its own small pool and lets the request wait a few seconds for it, so
    the common cases - a .srt beside the video, or an embedded text track -
    come back in the very same response.  A subliminal download is slower, so
    the page is given a pending flag and polls.

    Downloads take a language and a provider list, and their results are
    merged into the existing tracks rather than replacing them, so you can
    stack several searches and pick between the results.
    """

    def __init__(self, cfg, lib, workers=2):
        self.cfg = cfg
        self.lib = lib
        self._guard = threading.Lock()
        self._jobs = {}
        self._slots = threading.BoundedSemaphore(workers)
        # Looked up once: options() is called on every subtitle request and
        # this touches the filesystem.
        self._subliminal = bool(subliminal_available(cfg))

    # -- public ------------------------------------------------------------
    def options(self):
        """What the UI may offer for a download."""
        return {
            "subliminal": self._subliminal,
            "auto": self._auto_enabled(),
            "providers": available_providers(self.cfg),
            "languages": list(self.cfg.subtitle_languages),
            "default_language": self.cfg.subtitle_language,
        }

    def ensure(self, vid, wait=8.0, allow_download=False, language=None,
               providers=None):
        """Return {tracks, skipped, pending} or None if the id is unknown."""
        record = self.lib.get(vid)
        if not record:
            return None
        record = self._forget_missing(vid, record)

        if not allow_download:
            if not self._needs_work(record):
                return self._result(record.get("subtitles") or [], record,
                                    pending=False)
        else:
            if not self._may_download(record, language, providers):
                return self._result(record.get("subtitles") or [], record,
                                    pending=False)

        event = self._start(vid, allow_download, language, providers)
        if event is None:
            return self._result(record.get("subtitles") or [], record,
                                pending=False)

        finished = event.wait(max(0.0, wait))
        record = self.lib.get(vid) or {}
        return self._result(record.get("subtitles") or [], record,
                            pending=not finished)

    def _forget_missing(self, vid, record):
        """Drop tracks whose cached file has gone.

        A track is only a pointer into the cache, and the cache gets swept,
        so a pointer can outlive what it points at - in the player that is a
        subtitle option that serves a 404. Forgetting it also clears the way
        for the usual "nothing here yet" path to go and find a replacement.
        """
        tracks = record.get("subtitles") or []
        if not tracks:
            return record
        directory = Path(self.cfg.subtitle_dir)
        kept = [t for t in tracks
                if t.get("file") and (directory / str(t["file"])).is_file()]
        if len(kept) == len(tracks):
            return record
        log.info("%d cached subtitle track(s) for %s have gone; forgetting them",
                 len(tracks) - len(kept), vid)
        self.lib.put(vid, subtitles=kept)
        return self.lib.get(vid) or record

    def prefetch(self, vid):
        """Start local collection without waiting - used when a player opens."""
        record = self.lib.get(vid)
        if not record:
            return False
        if not self._needs_work(self._forget_missing(vid, record)):
            return False
        return self._start(vid, False, None, None) is not None

    # -- internals ----------------------------------------------------------
    def _auto_enabled(self):
        return bool(self.cfg.auto_subtitles) and self._subliminal

    def _needs_work(self, record):
        """Whether there is still something to try for this file.

        A local-only pass sets subs_checked, so that alone cannot gate the
        work any more: a file checked before auto-download was switched on,
        or checked while subliminal was missing, still deserves its turn.
        """
        if record.get("subtitles"):
            return False
        if not record.get("subs_checked"):
            return True
        return self._auto_enabled() and not record.get("subs_auto")

    @staticmethod
    def _attempt_key(language, providers):
        return f"{language or 'default'}:{','.join(sorted(providers or [])) or 'default'}"

    def _may_download(self, record, language, providers):
        """Each language/provider combination is only tried once."""
        tried = record.get("subs_tried") or []
        return self._attempt_key(language, providers) not in tried

    @staticmethod
    def _result(tracks, record, pending):
        return {
            "tracks": list(tracks or []),
            "skipped": list(record.get("subtitles_skipped") or []),
            "pending": bool(pending),
        }

    def _start(self, vid, allow_download, language, providers):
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
                target=self._run,
                args=(vid, path, allow_download, language, providers, event),
                name=f"subs-{vid}", daemon=True,
            ).start()
            return event

    def _run(self, vid, path, allow_download, language, providers, event):
        try:
            with self._slots:
                if allow_download:
                    self._do_download(vid, path, language, providers)
                else:
                    record = self.lib.get(vid) or {}
                    if not record.get("subs_checked"):
                        self._do_local(vid, path)
                    record = self.lib.get(vid) or {}
                    if not record.get("subtitles") and self._auto_enabled():
                        self._do_auto_download(vid, path)
        except Exception:                 # noqa: BLE001 - never kill the thread
            log.exception("on-demand subtitle collection failed for %s", path)
            self.lib.put(vid, subs_checked=True)
        finally:
            event.set()
            with self._guard:
                self._jobs.pop(vid, None)

    def _do_local(self, vid, path):
        info = self._info_for(path)
        tracks, skipped = collect(path, info, self.cfg.subtitle_dir, vid, self.cfg)
        self.lib.put(vid, {
            "subtitles": tracks,
            "subtitles_skipped": skipped,
            "subs_checked": True,
        })
        log.info("subtitles for %s: %d local track(s)", path.name, len(tracks))

    def _do_download(self, vid, path, language, providers):
        language = language or self.cfg.subtitle_language
        files = download_with_subliminal(path, self.cfg, language=language,
                                         providers=providers)

        record = self.lib.get(vid) or {}
        tracks = list(record.get("subtitles") or [])
        existing_ids = {t.get("id") for t in tracks}
        added = 0

        for source in files:
            index = 1
            while f"dl{index}" in existing_ids:
                index += 1
            track_id = f"dl{index}"
            name = f"{vid}.{track_id}.vtt"
            try:
                convert_sidecar(source, Path(self.cfg.subtitle_dir) / name, self.cfg)
            except (OSError, MediaError) as exc:
                log.warning("downloaded subtitle unusable: %s", exc)
                continue
            finally:
                # The staged copy is only needed until it has been converted.
                try:
                    if Path(source).name.startswith(".incoming-"):
                        Path(source).unlink()
                except OSError:
                    pass
            label = language.upper()
            if providers:
                label += " - " + ", ".join(providers)
            else:
                label += " (downloaded)"
            tracks.append({
                "id": track_id, "label": label[:48], "language": language,
                "file": name, "origin": "subliminal",
                "providers": list(providers or []),
            })
            existing_ids.add(track_id)
            added += 1

        tried = list(record.get("subs_tried") or [])
        key = self._attempt_key(language, providers)
        if key not in tried:
            tried.append(key)
        self.lib.put(vid, {
            "subtitles": tracks,
            "subs_checked": True,
            "subs_tried": tried,
        })
        log.info("subtitles for %s: %d downloaded (%s)", path.name, added, key)

    def _do_auto_download(self, vid, path):
        """Fetch a subtitle without being asked, and keep trying on failure.

        subliminal's plain run asks every configured provider at once and
        keeps the single best match, which is usually the end of it.  When it
        comes back empty the cause is normally one provider being down, rate
        limiting the request or missing this particular release - not the
        subtitle being absent everywhere - so the remaining providers each get
        a turn of their own before the file is given up on.  Attempts stop at
        the first one that actually yields a track, so the common case is
        still a single search and the fallbacks only cost anything when they
        are needed.
        """
        language = self.cfg.subtitle_language
        # None means "every provider, best match" and is always tried first.
        attempts = [None]
        for name in available_providers(self.cfg):
            if len(attempts) >= self.cfg.auto_subtitle_attempts:
                break
            attempts.append([name])

        found = False
        try:
            for providers in attempts:
                record = self.lib.get(vid) or {}
                if record.get("subtitles"):
                    found = True
                    break
                if not self._may_download(record, language, providers):
                    continue
                self._do_download(vid, path, language, providers)
                if (self.lib.get(vid) or {}).get("subtitles"):
                    found = True
                    break
        finally:
            # Recorded either way: without it every open of an episode with no
            # subtitle anywhere would start the whole search again.
            self.lib.put(vid, subs_auto=True)
        log.info("auto subtitles for %s: %s", path.name,
                 "found" if found else "nothing after %d attempt(s)" % len(attempts))
        return found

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
