"""HTTP server: library API, WebVTT, posters and Range video streaming.

Notes that matter on a Pi Zero:
  * Bodies are sent with os.sendfile where the platform allows it, so a 1080p
    stream costs almost no user-space CPU.
  * Long-lived video connections are capped separately from short ones, so a
    seek storm from a TV cannot exhaust the thread pool.
  * Client disconnects (every seek produces one) are swallowed silently
    instead of filling the journal with tracebacks.
"""

import json
import logging
import mimetypes
import os
import re
import socketserver
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import media, posters, subs
from .library import STATUS_READY
from .parse import normalize_key

log = logging.getLogger("http")

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# Only these files are ever served from disk as static assets.
STATIC_FILES = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "nav.js": "application/javascript; charset=utf-8",
}

PAGES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/selftest": "selftest.html",
}

CHUNK = 128 * 1024
MAX_BODY = 8192
FINISHED_RATIO = 0.9

_VID_RE = re.compile(r"^[0-9a-f]{6,16}$")
_TRACK_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# Enough to name the languages that actually turn up in release audio. An
# unknown code is shown as-is rather than guessed at.
_LANG_NAMES = {
    "en": "English", "eng": "English", "hi": "Hindi", "hin": "Hindi",
    "es": "Spanish", "spa": "Spanish", "fr": "French", "fre": "French",
    "fra": "French", "de": "German", "ger": "German", "deu": "German",
    "ja": "Japanese", "jpn": "Japanese", "pt": "Portuguese", "por": "Portuguese",
    "it": "Italian", "ita": "Italian", "ru": "Russian", "rus": "Russian",
    "ko": "Korean", "kor": "Korean", "zh": "Chinese", "chi": "Chinese",
    "zho": "Chinese", "ta": "Tamil", "tam": "Tamil", "te": "Telugu",
    "tel": "Telugu", "ar": "Arabic", "ara": "Arabic", "nl": "Dutch",
    "dut": "Dutch", "nld": "Dutch", "tr": "Turkish", "tur": "Turkish",
    "pl": "Polish", "pol": "Polish", "sv": "Swedish", "swe": "Swedish",
}

_CHANNEL_NAMES = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}


def _audio_tracks_json(record):
    """Describe every audio track the file carries, for the switcher.

    Positions are the order the tracks were mapped into the file, which is
    what the variant builder selects by - not the stream index in whatever
    the original container was.
    """
    out = []
    for position, stream in enumerate(record.get("audio_streams") or []):
        code = str(stream.get("lang") or "").strip().lower()
        channels = int(stream.get("channels") or 0)
        name = _LANG_NAMES.get(code)
        if name is None:
            name = code.upper() if code and code != "und" else ""
        shape = _CHANNEL_NAMES.get(channels) or (f"{channels}ch" if channels else "")
        label = " ".join(part for part in (name, shape) if part)
        title = str(stream.get("title") or "").strip()
        if title and title.lower() != name.lower():
            label = f"{label} - {title}" if label else title
        out.append({
            "track": position,
            "label": (label or f"Track {position + 1}")[:64],
            "language": code,
            "channels": channels,
            "codec": str(stream.get("codec") or ""),
        })
    return out
_POSTER_RE = re.compile(r"^[0-9a-f]{8,40}\.jpg$")
_RANGE_SPEC_RE = re.compile(r"^(\d*)-(\d*)$")


def parse_range(header, size):
    """Parse a Range header.

    Returns:
      None              - absent, malformed or non-byte unit; serve 200.
      "multi"           - more than one range; serve 200 (we do not do
                          multipart/byteranges).
      "unsatisfiable"   - syntactically valid but outside the file; serve 416.
      (start, end)      - inclusive byte offsets; serve 206.
    """
    if not header:
        return None
    header = header.strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].strip()
    if not spec:
        return None
    if "," in spec:
        return "multi"
    match = _RANGE_SPEC_RE.match(spec)
    if not match:
        return None
    first, last = match.group(1), match.group(2)
    if first == "" and last == "":
        return None
    if size <= 0:
        return "unsatisfiable"
    if first == "":
        suffix = int(last)
        if suffix == 0:
            return "unsatisfiable"
        start = max(0, size - suffix)
        end = size - 1
    else:
        start = int(first)
        if start >= size:
            return "unsatisfiable"
        end = size - 1 if last == "" else min(int(last), size - 1)
        if end < start:
            return "unsatisfiable"
    return (start, end)


class Context:
    """Everything the handler needs, assembled once in __main__."""

    def __init__(self, cfg, lib, pipeline, resolver, progress, subs_service=None):
        self.cfg = cfg
        self.lib = lib
        self.pipeline = pipeline
        self.resolver = resolver
        self.progress = progress
        # Subtitles are collected off the processing queue so pressing
        # "Subtitles" never waits behind an episode remux.
        self.subs = subs_service or subs.Service(cfg, lib)
        self.started = time.time()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "stream-server"
    sys_version = ""

    # -- framework ---------------------------------------------------------
    @property
    def ctx(self):
        return self.server.ctx

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def log_error(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # A TV seeking mid-stream aborts connections constantly.
            self.close_connection = True

    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path)
            query = urllib.parse.parse_qs(parsed.query)
            if self.command not in ("GET", "HEAD", "POST"):
                return self._error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")
            self._route(path, query)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            log.exception("error handling %s %s", self.command, self.path)
            try:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal error")
            except OSError:
                pass

    def _route(self, path, query):
        if self.command == "POST":
            return self._route_post(path)

        if path in PAGES:
            return self._send_page(PAGES[path])
        if path.startswith("/static/"):
            return self._send_static(path[len("/static/"):])

        if path == "/api/library":
            return self._api_library()
        if path == "/api/status":
            return self._api_status()
        if path == "/api/progress":
            return self._json(self.ctx.progress.snapshot())
        if path == "/api/search":
            return self._api_search(query)
        if path.startswith("/api/title/"):
            return self._api_title(path[len("/api/title/"):])
        if path.startswith("/api/subs/"):
            return self._api_subs(path[len("/api/subs/"):])
        if path.startswith("/video/"):
            return self._serve_video(path[len("/video/"):])
        if path.startswith("/sub/"):
            return self._serve_subtitle(path[len("/sub/"):])
        if path.startswith("/poster/"):
            return self._serve_poster(path[len("/poster/"):])
        if path == "/placeholder":
            return self._serve_placeholder(query)
        if path == "/healthz":
            return self._json({"ok": True})
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def _route_post(self, path):
        payload = self._read_json()
        if payload is None:
            return self._error(HTTPStatus.BAD_REQUEST, "expected a JSON object")

        if path == "/api/progress":
            return self._post_progress(payload)
        if path == "/api/finished":
            return self._post_finished(payload)
        if path == "/api/audio-delay":
            return self._post_audio_delay(payload)
        if path == "/api/audio-track":
            return self._post_audio_track(payload)
        if path == "/api/sub-offset":
            return self._post_sub_offset(payload)
        if path == "/api/delete":
            return self._post_delete(payload)
        if path == "/api/override":
            return self._post_override(payload)
        if path == "/api/rescan":
            self.ctx.pipeline.request_rescan()
            return self._json({"ok": True})
        if path == "/api/subs/fetch":
            vid = str(payload.get("vid", ""))
            if not _VID_RE.match(vid):
                return self._error(HTTPStatus.BAD_REQUEST, "bad id")
            language = payload.get("language")
            if language is not None:
                language = str(language)[:16]
                if not subs.valid_language(language):
                    return self._error(HTTPStatus.BAD_REQUEST, "bad language code")
            # Only provider names this build of subliminal actually offers.
            allowed = set(self.ctx.subs.options()["providers"])
            raw = payload.get("providers") or []
            if not isinstance(raw, list):
                return self._error(HTTPStatus.BAD_REQUEST, "providers must be a list")
            providers = [str(p)[:40] for p in raw[:8] if str(p) in allowed]
            # A download is network-bound, so give it a short head start and
            # let the page poll rather than holding the connection open.
            result = self.ctx.subs.ensure(vid, wait=3.0, allow_download=True,
                                          language=language, providers=providers)
            if result is None:
                return self._error(HTTPStatus.NOT_FOUND, "not found")
            result.update(self.ctx.subs.options())
            return self._json(result, status=HTTPStatus.ACCEPTED)
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    # -- responses -----------------------------------------------------------
    def _json(self, obj, status=HTTPStatus.OK, cache=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache or "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status, message):
        self._json({"error": message}, status=status)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0 or length > MAX_BODY:
            return None
        try:
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, OSError):
            return None
        return data if isinstance(data, dict) else None

    def _send_bytes(self, body, content_type, cache=None, status=HTTPStatus.OK):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_page(self, name):
        path = WEB_DIR / name
        try:
            body = path.read_bytes()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "page missing")
        self._send_bytes(body, "text/html; charset=utf-8", cache="no-cache")

    def _send_static(self, name):
        if name not in STATIC_FILES:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        try:
            body = (WEB_DIR / name).read_bytes()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        self._send_bytes(body, STATIC_FILES[name], cache="no-cache")

    # -- API -----------------------------------------------------------------
    def _api_library(self):
        tree = self.ctx.lib.tree()
        tree["continue"] = self._continue_watching()
        tree["dry_run"] = self.ctx.cfg.dry_run
        self._json(tree)

    def _continue_watching(self):
        progress = self.ctx.progress.snapshot()
        items = self.ctx.lib.all_items()
        out = []
        for vid, entry in progress.items():
            if entry.get("finished"):
                continue
            record = items.get(vid)
            if not record:
                continue
            replacement = record.get("replaced_by")
            if replacement and replacement in items:
                continue      # this original was superseded by a processed copy
            position = float(entry.get("position") or 0)
            duration = float(entry.get("duration") or record.get("duration") or 0)
            if position < 30 or duration <= 0:
                continue
            if duration and position / duration >= FINISHED_RATIO:
                continue
            label = (record.get("canonical_title") or record.get("series_title")
                     or record.get("title") or record.get("filename"))
            subtitle = ""
            if record.get("kind") == "series" and record.get("episode") is not None:
                subtitle = f"S{int(record.get('season') or 1):02d}E{int(record['episode']):02d}"
                if record.get("episode_title"):
                    subtitle += f" - {record['episode_title']}"
            out.append({
                "vid": vid,
                "title": label,
                "subtitle": subtitle,
                "poster": record.get("poster"),
                "kind": record.get("kind"),
                "status": record.get("status", STATUS_READY),
                "position": position,
                "duration": duration,
                "percent": round(100 * position / duration, 1) if duration else 0,
                "updated": entry.get("updated", 0),
            })
        out.sort(key=lambda item: item["updated"], reverse=True)
        return out[:20]

    def _api_status(self):
        status = self.ctx.pipeline.status()
        status["uptime"] = round(time.time() - self.ctx.started)
        status["version"] = __import__("stream_server").__version__
        status["counts"] = self.ctx.lib.counts()
        self._json(status)

    def _api_title(self, raw):
        key = normalize_key(urllib.parse.unquote(raw))
        if _VID_RE.match(raw):
            record = self.ctx.lib.get(raw)
            if not record:
                return self._error(HTTPStatus.NOT_FOUND, "not found")
            return self._json(self._detail(record))
        tree = self.ctx.lib.tree()
        for series in tree["series"]:
            if series["key"] == key:
                return self._json(series)
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def _detail(self, record):
        return {
            "vid": record["vid"],
            "kind": record.get("kind"),
            "title": self.ctx.lib.display_title(record),
            "episode_title": record.get("episode_title", ""),
            "season": record.get("season"),
            "episode": record.get("episode"),
            "year": record.get("year"),
            "poster": record.get("poster"),
            "overview": record.get("overview", ""),
            "status": record.get("status", STATUS_READY),
            "duration": record.get("duration", 0),
            "vcodec": record.get("vcodec", ""),
            "height": record.get("height", 0),
            "size": record.get("size", 0),
            "audio_delay_ms": record.get("audio_delay_ms", 0),
            "audio_track": record.get("audio_track", 0),
            "audio_tracks": _audio_tracks_json(record),
            "sub_offset_ms": record.get("sub_offset_ms", 0),
            "filename": record.get("filename", ""),
            "confidence": record.get("confidence", 0),
            "reasons": record.get("parse_reasons", []),
            "subtitles": record.get("subtitles", []),
            "subtitles_skipped": record.get("subtitles_skipped", []),
            "next": self._next_json(record),
        }

    def _next_json(self, record):
        """Just enough about the following episode to offer it."""
        nxt = self.ctx.lib.next_episode(record["vid"])
        if not nxt:
            return None
        return {
            "vid": nxt["vid"],
            "title": self.ctx.lib.display_title(nxt),
            "season": nxt.get("season"),
            "episode": nxt.get("episode"),
            "episode_title": nxt.get("episode_title", ""),
            "status": nxt.get("status", STATUS_READY),
        }

    def _api_subs(self, raw):
        vid = raw.strip("/")
        if not _VID_RE.match(vid):
            return self._error(HTTPStatus.BAD_REQUEST, "bad id")
        # Wait a few seconds for local extraction so a sidecar .srt or an
        # embedded track comes back in this very response.
        result = self.ctx.subs.ensure(vid, wait=8.0)
        if result is None:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        result.update(self.ctx.subs.options())
        self._json(result)

    def _api_search(self, query):
        """Proxy for the Fix title screen."""
        kind = (query.get("kind", ["series"])[0] or "series").lower()
        term = (query.get("q", [""])[0] or "").strip()[:120]
        if not term:
            return self._json({"results": []})
        resolver = self.ctx.resolver
        if resolver is None or not resolver.enabled:
            return self._json({"results": [], "note": "lookups are disabled"})
        try:
            if kind == "series":
                found = resolver._resolve_series([term], None)
            else:
                found = resolver._resolve_movie([term], None, None)
        except Exception as exc:          # noqa: BLE001
            return self._json({"results": [], "note": f"lookup failed: {exc}"})
        results = [found] if found else []
        return self._json({"results": [
            {"title": r.get("title"), "year": r.get("year"),
             "source": r.get("source"), "source_id": r.get("source_id")}
            for r in results
        ]})

    def _post_progress(self, payload):
        vid = str(payload.get("vid", ""))
        if not _VID_RE.match(vid) or not self.ctx.lib.get(vid):
            return self._error(HTTPStatus.BAD_REQUEST, "bad id")
        try:
            position = max(0.0, float(payload.get("position", 0)))
            duration = max(0.0, float(payload.get("duration", 0)))
        except (TypeError, ValueError):
            return self._error(HTTPStatus.BAD_REQUEST, "bad numbers")
        finished = bool(duration and position / duration >= FINISHED_RATIO)
        with self.ctx.progress.mutate() as data:
            entry = data.setdefault(vid, {})
            entry.update({
                "position": round(position, 2),
                "duration": round(duration, 2),
                "updated": time.time(),
            })
            if finished:
                entry["finished"] = True
            elif duration and position / duration < FINISHED_RATIO - 0.3:
                entry.pop("finished", None)
        self._json({"ok": True, "finished": finished})

    def _post_finished(self, payload):
        vid = str(payload.get("vid", ""))
        if not _VID_RE.match(vid):
            return self._error(HTTPStatus.BAD_REQUEST, "bad id")
        finished = bool(payload.get("finished", True))
        with self.ctx.progress.mutate() as data:
            entry = data.setdefault(vid, {})
            entry["updated"] = time.time()
            if finished:
                entry["finished"] = True
            else:
                entry.pop("finished", None)
                entry["position"] = 0
        self.ctx.progress.flush(force=True)
        self._json({"ok": True})

    def _post_audio_delay(self, payload):
        vid = str(payload.get("vid", ""))
        if not _VID_RE.match(vid) or not self.ctx.lib.get(vid):
            return self._error(HTTPStatus.BAD_REQUEST, "bad id")
        try:
            delay = int(payload.get("ms", 0))
        except (TypeError, ValueError):
            return self._error(HTTPStatus.BAD_REQUEST, "bad delay")
        if abs(delay) > 10000:
            return self._error(HTTPStatus.BAD_REQUEST, "delay must be within +/- 10000 ms")
        self.ctx.pipeline.request_shift(vid, delay)
        self._json({"ok": True, "queued": True, "ms": delay},
                   status=HTTPStatus.ACCEPTED)

    def _post_audio_track(self, payload):
        vid = str(payload.get("vid", ""))
        record = self.ctx.lib.get(vid) if _VID_RE.match(vid) else None
        if not record:
            return self._error(HTTPStatus.BAD_REQUEST, "bad id")
        try:
            track = int(payload.get("track", 0))
        except (TypeError, ValueError):
            return self._error(HTTPStatus.BAD_REQUEST, "bad track")
        available = len(record.get("audio_streams") or []) or 1
        if not 0 <= track < available:
            return self._error(HTTPStatus.BAD_REQUEST,
                               f"track must be between 1 and {available}")
        self.ctx.pipeline.request_audio_track(vid, track)
        self._json({"ok": True, "queued": True, "track": track},
                   status=HTTPStatus.ACCEPTED)

    def _post_sub_offset(self, payload):
        """Remember how far this title's subtitles are out.

        Nothing is rebuilt: the player shifts the cues it already has, so
        this only has to survive being closed and reopened.  Subtitle packs
        are usually out by the same amount across a whole season, which is
        the case worth not making someone fix twice.
        """
        vid = str(payload.get("vid", ""))
        record = self.ctx.lib.get(vid) if _VID_RE.match(vid) else None
        if not record:
            return self._error(HTTPStatus.BAD_REQUEST, "bad id")
        try:
            offset = int(payload.get("offset_ms", 0))
        except (TypeError, ValueError):
            return self._error(HTTPStatus.BAD_REQUEST, "bad offset")
        if not -120000 <= offset <= 120000:
            return self._error(HTTPStatus.BAD_REQUEST,
                               "offset must be within two minutes")
        self.ctx.lib.put(vid, sub_offset_ms=offset)
        self._json({"ok": True, "offset_ms": offset})

    def _post_delete(self, payload):
        """Delete the titles whose ids were given.

        The client sends an explicit list of ids rather than a series key or a
        season number: deleting is the one thing here that cannot be undone,
        so the server removes exactly what it was named and never works out
        for itself what a request was supposed to match.

        dry_run deliberately does not apply.  It exists so the automatic
        pipeline cannot eat originals unattended; this is someone pressing
        delete and then confirming it, and silently doing nothing would be
        worse than doing it.
        """
        raw = payload.get("vids")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            return self._error(HTTPStatus.BAD_REQUEST, "expected vids")
        if len(raw) > 500:
            return self._error(HTTPStatus.BAD_REQUEST, "too many ids at once")

        vids = []
        for entry in raw:
            vid = str(entry)
            if not _VID_RE.match(vid):
                return self._error(HTTPStatus.BAD_REQUEST, f"bad id {vid!r}")
            if self.ctx.lib.get(vid):
                vids.append(vid)
        if not vids:
            return self._error(HTTPStatus.NOT_FOUND, "nothing to delete")

        files = 0
        freed = 0
        for vid in vids:
            # Re-checked each time round: one id can take another's record
            # with it, and deleting a record twice is not an error worth
            # raising but is worth not counting twice.
            if not self.ctx.lib.get(vid):
                continue
            related = self.ctx.lib.related_vids(vid)
            removed, bytes_freed = self.ctx.lib.delete(vid)
            files += len(removed)
            freed += bytes_freed
            with self.ctx.progress.mutate() as data:
                for gone in related:
                    data.pop(gone, None)
        self.ctx.progress.flush(force=True)
        self._json({"ok": True, "titles": len(vids), "files": files,
                    "freed": freed, "freed_text": media.human_bytes(freed)})

    def _post_override(self, payload):
        vid = str(payload.get("vid", ""))
        if not _VID_RE.match(vid) or not self.ctx.lib.get(vid):
            return self._error(HTTPStatus.BAD_REQUEST, "bad id")
        if payload.get("clear"):
            self.ctx.lib.clear_override(vid)
            self.ctx.pipeline.request_rescan()
            return self._json({"ok": True, "cleared": True})
        applied = self.ctx.lib.set_override(vid, payload.get("fields") or {})
        if not applied:
            return self._error(HTTPStatus.BAD_REQUEST, "nothing to apply")
        self._json({"ok": True, "applied": applied})

    # -- media ---------------------------------------------------------------
    def _serve_poster(self, name):
        name = name.strip("/")
        if not _POSTER_RE.match(name):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        resolver = self.ctx.resolver
        path = resolver.poster_path(name) if resolver else None
        if path is None:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        try:
            body = path.read_bytes()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        self._send_bytes(body, "image/jpeg", cache="public, max-age=604800, immutable")

    def _serve_placeholder(self, query):
        label = (query.get("t", [""])[0] or "?")[:80]
        kind = (query.get("k", ["movie"])[0] or "movie")[:10]
        body = posters.placeholder_svg(label, kind)
        self._send_bytes(body, "image/svg+xml; charset=utf-8",
                         cache="public, max-age=86400")

    def _serve_subtitle(self, raw):
        parts = raw.strip("/").split("/")
        if len(parts) != 2 or not parts[1].endswith(".vtt"):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        vid, track_file = parts[0], parts[1][:-4]
        if not _VID_RE.match(vid) or not _TRACK_RE.match(track_file):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        record = self.ctx.lib.get(vid)
        if not record:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        track = next((t for t in record.get("subtitles", [])
                      if t.get("id") == track_file), None)
        if not track:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        # The filename comes from our own index, but it is still re-validated
        # against the subtitle directory before anything is read.
        candidate = (self.ctx.cfg.subtitle_dir / track["file"]).resolve()
        try:
            candidate.relative_to(self.ctx.cfg.subtitle_dir.resolve())
        except ValueError:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        try:
            body = candidate.read_bytes()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        self._send_bytes(body, "text/vtt; charset=utf-8", cache="no-cache")

    def _serve_video(self, raw):
        vid = raw.strip("/")
        if not _VID_RE.match(vid):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        path = self.ctx.lib.path_for(vid)
        if path is None:
            return self._error(HTTPStatus.NOT_FOUND, "not found")

        acquired = self.server.stream_sem.acquire(blocking=False)
        if not acquired:
            self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
            self.send_header("Content-Length", "0")
            self.send_header("Retry-After", "2")
            self.end_headers()
            return
        try:
            self._stream_file(path)
        finally:
            self.server.stream_sem.release()

    def _stream_file(self, path):
        try:
            stat = path.stat()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        size = stat.st_size
        content_type = mimetypes.guess_type(path.name)[0] or "video/mp4"

        requested = parse_range(self.headers.get("Range"), size)

        if requested == "unsatisfiable":
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            return

        if isinstance(requested, tuple):
            start, end = requested
            length = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            start, length = 0, size
            self.send_response(HTTPStatus.OK)

        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        if self.command == "HEAD" or length == 0:
            return

        try:
            with path.open("rb") as fh:
                if not self._sendfile(fh, start, length):
                    fh.seek(start)
                    self._copy(fh, length)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # Normal when the viewer seeks or closes the player.
            self.close_connection = True
        except OSError as exc:
            log.debug("stream aborted: %s", exc)
            self.close_connection = True

    def _sendfile(self, fh, offset, count):
        """Zero-copy send.  Returns False if the platform cannot do it."""
        sendfile = getattr(os, "sendfile", None)
        if sendfile is None:
            return False
        try:
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            raise
        sent = 0
        out_fd = self.connection.fileno()
        in_fd = fh.fileno()
        while sent < count:
            try:
                written = sendfile(out_fd, in_fd, offset + sent, count - sent)
            except (BrokenPipeError, ConnectionResetError):
                raise
            except OSError:
                if sent == 0:
                    return False      # fall back to read/write
                raise
            if written == 0:
                break
            sent += written
        return True

    def _copy(self, fh, length):
        remaining = length
        while remaining > 0:
            chunk = fh.read(min(CHUNK, remaining))
            if not chunk:
                break
            self.wfile.write(chunk)
            remaining -= len(chunk)


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, address, ctx):
        self.ctx = ctx
        self.thread_sem = threading.BoundedSemaphore(ctx.cfg.max_threads)
        self.stream_sem = threading.BoundedSemaphore(ctx.cfg.max_streams)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.thread_sem.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Length: 0\r\nRetry-After: 1\r\n"
                    b"Connection: close\r\n\r\n"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.thread_sem.release()

    def handle_error(self, request, client_address):
        import sys
        exc_type = sys.exc_info()[0]
        if exc_type in (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        log.exception("error serving %s", client_address)
