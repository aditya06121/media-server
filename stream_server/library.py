"""The library index: discovery, identity, title enrichment and path safety.

Identity
    Every video gets ``vid``, a 12-hex-character digest of its root-relative
    path.  The browser only ever sees that.  A path never crosses the HTTP
    boundary in either direction.

Title enrichment ladder (first win applies)
    1. A manual override from overrides.json or the "Fix title" screen.
    2. An .nfo beside the file - often carries an IMDb id outright.
    3. Container metadata tags written by taggers (show, season_number, title).
    4. Filename and folder parsing.
    5. TVMaze / TMDB, which also supplies the canonical spelling.
"""

import hashlib
import logging
import os
import re
import time
from pathlib import Path

from . import parse
from .parse import (PARSE_GENERATION, VIDEO_EXTS, normalize_key,
                    parse_media_path)
from .store import JsonStore

log = logging.getLogger("library")

STATUS_READY = "ready"
STATUS_QUEUED = "queued"
STATUS_PROCESSING = "processing"
STATUS_MAY_NOT_PLAY = "may_not_play"
STATUS_FAILED = "failed"
STATUS_SOURCE = "source"

_IMDB_RE = re.compile(r"\b(tt\d{7,9})\b")
_NFO_TITLE_RE = re.compile(r"<title>\s*([^<]{1,200}?)\s*</title>", re.I)
_NFO_SHOWTITLE_RE = re.compile(r"<showtitle>\s*([^<]{1,200}?)\s*</showtitle>", re.I)
_NFO_YEAR_RE = re.compile(r"<year>\s*((?:19|20)\d{2})\s*</year>", re.I)
_NFO_SEASON_RE = re.compile(r"<season>\s*(\d{1,3})\s*</season>", re.I)
_NFO_EPISODE_RE = re.compile(r"<episode>\s*(\d{1,4})\s*</episode>", re.I)
MAX_NFO_BYTES = 256 * 1024


# A video id is the first 12 hex characters of a sha1; nothing else in the
# subtitle cache is named that way.
_VID_RE = re.compile(r"^[0-9a-f]{12}$")


def make_vid(root_label, rel_path):
    digest = hashlib.sha1(f"{root_label}:{rel_path}".encode("utf-8")).hexdigest()
    return digest[:12]


def read_nfo(video_path):
    """Pull what we can from a sibling .nfo.

    Deliberately regex-based, not an XML parse: scene .nfo files are frequently
    not well-formed, and parsing untrusted XML buys an attack surface for no
    benefit here.
    """
    video_path = Path(video_path)
    candidates = []
    try:
        for entry in video_path.parent.iterdir():
            if entry.is_file() and entry.suffix.lower() == ".nfo":
                # Prefer one matching the video's stem.
                priority = 0 if entry.stem.lower() == video_path.stem.lower() else 1
                candidates.append((priority, entry))
    except OSError:
        return {}
    if not candidates:
        return {}
    candidates.sort()

    out = {}
    for _priority, entry in candidates[:3]:
        try:
            if entry.stat().st_size > MAX_NFO_BYTES:
                continue
            text = entry.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        imdb = _IMDB_RE.search(text)
        if imdb and "imdb_id" not in out:
            out["imdb_id"] = imdb.group(1)
        show = _NFO_SHOWTITLE_RE.search(text)
        title = _NFO_TITLE_RE.search(text)
        if show and "series_title" not in out:
            out["series_title"] = show.group(1).strip()
        if title and "title" not in out:
            out["title"] = title.group(1).strip()
        year = _NFO_YEAR_RE.search(text)
        if year and "year" not in out:
            out["year"] = int(year.group(1))
        season = _NFO_SEASON_RE.search(text)
        if season and "season" not in out:
            out["season"] = int(season.group(1))
        episode = _NFO_EPISODE_RE.search(text)
        if episode and "episode" not in out:
            out["episode"] = int(episode.group(1))
    return out


def tags_from_probe(info):
    """Title hints written into the container by Sonarr, Plex, MakeMKV, etc."""
    return tags_from_dict(getattr(info, "tags", None))


def tags_from_dict(tags):
    tags = tags or {}
    out = {}
    show = tags.get("show") or tags.get("series")
    if show and len(show) < 160:
        out["series_title"] = show.strip()
    title = tags.get("title")
    if title and len(title) < 200:
        out["title"] = title.strip()
    for source, target in (("season_number", "season"), ("episode_sort", "episode"),
                           ("episode_id", "episode")):
        value = tags.get(source)
        if value and str(value).strip().isdigit() and target not in out:
            out[target] = int(str(value).strip())
    date = tags.get("date") or tags.get("year")
    if date:
        match = re.search(r"(19|20)\d{2}", str(date))
        if match:
            out["year"] = int(match.group(0))
    return out


class Library:
    def __init__(self, cfg, resolver=None):
        self.cfg = cfg
        self.resolver = resolver
        self.index = JsonStore(cfg.state_dir / "library.json",
                               default={"items": {}, "scanned": 0}, min_interval=5.0)
        self.overrides = JsonStore(cfg.state_dir / "overrides.json",
                                   default={}, min_interval=2.0)
        self.probe_cache = JsonStore(cfg.state_dir / "probes.json",
                                     default={}, min_interval=10.0)
        # "library" first, so a path that is under both roots is labelled as
        # an output.  When the two are the same folder there is only one root,
        # or every file would be indexed twice under two different ids.
        self._roots = {"library": cfg.library_root}
        if not cfg.single_root:
            self._roots["downloads"] = cfg.download_root

    # -- path safety -------------------------------------------------------
    def safe_path(self, raw_path):
        """Return a real path only if it sits inside an allowed media root.

        realpath() is used rather than normpath() so symlinks that point out of
        the tree are rejected too, not just ``..`` sequences.
        """
        if not raw_path:
            return None
        try:
            candidate = Path(os.path.realpath(str(raw_path)))
        except (OSError, ValueError):
            return None
        for root in self.cfg.media_roots:
            try:
                root_real = Path(os.path.realpath(str(root)))
            except (OSError, ValueError):
                continue
            try:
                candidate.relative_to(root_real)
            except ValueError:
                continue
            return candidate
        return None

    def path_for(self, vid):
        """Resolve a video id to a verified on-disk path, or None."""
        if not vid or not re.fullmatch(r"[0-9a-f]{6,16}", str(vid)):
            return None
        item = self.get(vid)
        if not item:
            return None
        active = item.get("play_path") or item.get("path")
        path = self.safe_path(active)
        if path is None or not path.is_file():
            return None
        return path

    def get(self, vid):
        with self.index.mutate() as data:
            item = data["items"].get(vid)
        return dict(item) if item else None

    def put(self, vid, fields=None, **kwargs):
        """Merge fields into an item.  Accepts a dict, keywords, or both."""
        merged = dict(fields or {})
        merged.update(kwargs)
        merged.pop("vid", None)
        with self.index.mutate() as data:
            item = data["items"].setdefault(vid, {})
            item.update(merged)
            item["vid"] = vid
            return dict(item)

    def all_items(self):
        with self.index.mutate() as data:
            return {k: dict(v) for k, v in data["items"].items()}

    # -- probing -----------------------------------------------------------
    def probe_cached(self, path):
        """ffprobe a file at most once per (size, mtime)."""
        from . import media
        path = Path(path)
        try:
            stat = path.stat()
        except OSError:
            return None
        cache_key = str(path)
        signature = f"{stat.st_size}:{int(stat.st_mtime)}"
        with self.probe_cache.mutate() as data:
            entry = data.get(cache_key)
        if entry and entry.get("sig") == signature:
            return entry
        try:
            info = media.probe(path, self.cfg.ffprobe)
        except media.MediaError as exc:
            log.info("ffprobe failed for %s: %s", path.name, exc)
            entry = {"sig": signature, "error": str(exc)[:200]}
            with self.probe_cache.mutate() as data:
                data[cache_key] = entry
            return entry
        audio = info.audio[0] if info.audio else None
        entry = {
            "sig": signature,
            "duration": round(info.duration, 2),
            "size": info.size,
            "vcodec": info.video_codec,
            "acodec": audio.codec if audio else "",
            "achannels": audio.channels if audio else 0,
            # Every audio track, in mapped order, so the switcher can list
            # them without a second ffprobe.
            "audio": [
                {"i": a.type_index, "codec": a.codec, "channels": a.channels,
                 "lang": a.language, "title": a.title}
                for a in info.audio
            ],
            "width": info.video.width if info.video else 0,
            "height": info.video.height if info.video else 0,
            "subs": [
                {"i": s.type_index, "codec": s.codec, "lang": s.language, "title": s.title}
                for s in info.subtitles
            ],
            "tags": info.tags,
        }
        with self.probe_cache.mutate() as data:
            data[cache_key] = entry
        return entry

    def forget_probe(self, path):
        with self.probe_cache.mutate() as data:
            data.pop(str(path), None)

    # -- discovery ---------------------------------------------------------
    def iter_video_files(self, root, exclude=None):
        """Yield (relative parts, absolute path) for every usable video.

        exclude names directories not to descend into, and defaults to the
        other media roots.  The output folder normally sits inside the
        download folder, so walking the downloads would otherwise index every
        converted file a second time - once as a download and once as a
        library file - which is the duplicate listing this project began with.
        """
        root = Path(root)
        if not root.is_dir():
            return
        try:
            root_real = Path(os.path.realpath(root))
        except OSError:
            return
        skip = set()
        for other in (self._roots.values() if exclude is None else exclude):
            try:
                other_real = Path(os.path.realpath(str(other)))
            except OSError:
                continue
            if other_real != root_real:
                skip.add(other_real)

        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            # Do not descend into our own working directories, nor into
            # another root that happens to live inside this one.
            keep = []
            for name in dirnames:
                if name.startswith("."):
                    continue
                try:
                    if Path(os.path.realpath(os.path.join(dirpath, name))) in skip:
                        continue
                except OSError:
                    continue
                keep.append(name)
            dirnames[:] = keep
            for filename in filenames:
                if filename.startswith("."):
                    continue
                suffix = Path(filename).suffix.lower()
                if suffix not in VIDEO_EXTS:
                    continue
                absolute = Path(dirpath) / filename
                try:
                    if absolute.is_symlink():
                        continue
                    size = absolute.stat().st_size
                except OSError:
                    continue
                if size < self.cfg.min_video_bytes:
                    continue
                rel = absolute.relative_to(root)
                if parse.is_junk_path(rel.parts):
                    continue
                yield rel.parts, absolute

    def scan(self, resolve_online=True):
        """Walk both roots and refresh the index.  Safe to call repeatedly."""
        seen = set()
        for label, root in self._roots.items():
            for rel_parts, absolute in self.iter_video_files(root):
                vid = make_vid(label, "/".join(rel_parts))
                seen.add(vid)
                try:
                    self._upsert(vid, label, rel_parts, absolute, resolve_online)
                except Exception:          # one bad file must not stop the scan
                    log.exception("failed to index %s", absolute)

        # Drop entries whose files are gone, unless the pipeline owns them.
        with self.index.mutate() as data:
            for vid in list(data["items"]):
                if vid in seen:
                    continue
                item = data["items"][vid]
                if item.get("status") in (STATUS_PROCESSING, STATUS_QUEUED):
                    continue
                data["items"].pop(vid, None)
            data["scanned"] = time.time()
        self.index.flush(force=True)
        self._reconcile_flagged_codecs()
        self._sweep_subtitle_cache()
        return len(seen)

    def _reconcile_flagged_codecs(self):
        """Bring stored "may not play" labels into line with flag_codecs.

        The label is stored on the record, and a file already in the library
        never changes on disk, so nothing would ever re-derive it: a codec
        added to the setting would never start flagging, and one removed
        would never stop.  Taking a codec off the list has to be able to
        clear the label it put there.

        Only a settled status is touched.  Processing, queued, failed and
        source all mean something the codec has no say in.
        """
        changed = []
        with self.index.mutate() as data:
            for vid, record in data["items"].items():
                codec = (record.get("vcodec") or "").lower()
                if not codec:
                    continue
                flagged = codec in self.cfg.flag_codecs
                if bool(record.get("flagged_codec")) == flagged:
                    continue
                record["flagged_codec"] = flagged
                if record.get("status") in (STATUS_READY, STATUS_MAY_NOT_PLAY):
                    record["status"] = STATUS_MAY_NOT_PLAY if flagged else STATUS_READY
                changed.append(record.get("filename") or vid)
        if changed:
            self.index.flush(force=True)
            log.info("relabelled %d title(s) after a flag_codecs change: %s",
                     len(changed), ", ".join(sorted(changed)[:5]))

    def _sweep_subtitle_cache(self):
        """Delete cached subtitles that no title in the index still lists.

        A subtitle is named after the id of the video it was taken from, and
        that id comes from the file's path, so relocating an episode into the
        library folder gives it a new one and strands the old subtitle. The
        per-episode delete only knows about the tracks currently listed, so
        without this sweep the cache only ever grows.

        What decides is the tracks the index actually points at, not the name
        the file happens to carry: the pipeline extracts subtitles from the
        source and then hands the list to the converted copy, so a live
        track's filename routinely names a source that no longer exists.
        Going by the prefix alone deleted those.

        Everything here is derived data: anything deleted by mistake is
        downloaded or extracted again on demand.
        """
        directory = Path(self.cfg.subtitle_dir)
        try:
            names = list(directory.iterdir())
        except OSError:
            return
        items = self.index.snapshot().get("items") or {}
        if not items:
            # An empty index is more likely a bad scan than an empty library,
            # and that is not a reason to throw the whole cache away.
            return
        live = set(items)
        claimed = set()
        for record in items.values():
            if not isinstance(record, dict):
                continue
            for track in record.get("subtitles") or []:
                if isinstance(track, dict) and track.get("file"):
                    claimed.add(str(track["file"]))
        removed = 0
        for entry in names:
            name = entry.name
            # Leave partial downloads alone: they belong to work in flight.
            if name.startswith(".") or not entry.is_file():
                continue
            if name in claimed:
                continue
            vid = name.split(".", 1)[0]
            if not _VID_RE.match(vid) or vid in live:
                continue
            try:
                entry.unlink()
            except OSError as exc:
                log.info("could not sweep stale subtitle %s: %s", name, exc)
                continue
            removed += 1
        if removed:
            log.info("swept %d stale subtitle file(s)", removed)

    def vid_for(self, path):
        """The id a scan would give this path, or None if it is outside.

        The pipeline has to agree with the scan about a file's id, and it
        cannot work the label out from which step it is in: when the library
        and download folders are the same, a produced file and a source file
        live in the same place.
        """
        try:
            real = Path(os.path.realpath(str(path)))
        except OSError:
            return None
        for label, root in self._roots.items():
            try:
                rel = real.relative_to(Path(os.path.realpath(str(root))))
            except (OSError, ValueError):
                continue
            return make_vid(label, str(rel).replace(os.sep, "/"))
        return None

    def related_vids(self, vid, exclude=()):
        """A title's own record plus any record it superseded.

        An episode normally has two records: the source that was processed and
        the library file that replaced it.  The grid only ever shows the
        second, so deleting "the episode" has to take both - otherwise the
        source reappears as unprocessed and is converted all over again.
        """
        with self.index.mutate() as data:
            items = data["items"]
            if vid not in items:
                return []
            found = [vid]
            # Never travel through an excluded id either: sparing a copy but
            # taking the source it was made from is not sparing it.
            keep = {str(item) for item in exclude}
            target = self._identity(items[vid])
            for other, record in items.items():
                if other == vid or other in keep:
                    continue
                # The source this copy replaced.
                if record.get("replaced_by") == vid:
                    found.append(other)
                    continue
                # Another copy of the same episode.  The grid collapses these
                # into one row and only ever hands out the winner's id, so
                # without this "delete the episode" leaves the loser on disk
                # and it reappears in the grid the moment the winner is gone.
                if (self._identity_is_specific(target)
                        and self._identity(record) == target):
                    found.append(other)
                    for third, candidate in items.items():
                        if (third not in found and third not in keep
                                and candidate.get("replaced_by") == other):
                            found.append(third)
        return found

    def next_episode(self, vid):
        """The episode that follows this one, or None.

        Walks the same de-duplicated set the grid shows, so it never hands
        back a copy that was collapsed out of view, and crosses into the next
        season when a season runs out.  Only a playable episode counts: there
        is no sense auto-advancing into something that will not start.
        """
        record = self.get(vid)
        if not record or record.get("kind") != "series":
            return None
        if record.get("episode") is None:
            return None
        name = normalize_key(record.get("canonical_title")
                            or record.get("series_title")
                            or record.get("title") or "")
        if not name:
            return None

        here = (record.get("season") or 1, record.get("episode"))
        best = None
        for candidate in self.visible_items().values():
            if candidate.get("kind") != "series":
                continue
            if candidate.get("episode") is None:
                continue
            if candidate.get("status") not in (STATUS_READY, STATUS_MAY_NOT_PLAY):
                continue
            other = normalize_key(candidate.get("canonical_title")
                                  or candidate.get("series_title")
                                  or candidate.get("title") or "")
            if other != name:
                continue
            spot = (candidate.get("season") or 1, candidate.get("episode"))
            if spot <= here:
                continue
            if best is None or spot < best[0]:
                best = (spot, candidate)
        return best[1] if best else None

    def duplicate_outputs(self, vid):
        """Other finished copies of the same title as vid.

        Only library files: an unprocessed source in the download folder is
        the pipeline's own business and is cleaned up with its group.
        """
        with self.index.mutate() as data:
            items = data["items"]
            record = items.get(vid)
            if not record:
                return []
            target = self._identity(record)
            if not self._identity_is_specific(target):
                return []
            return [other for other, candidate in items.items()
                    if other != vid
                    and candidate.get("root") == "library"
                    and self._identity(candidate) == target]

    def delete(self, vid, exclude=()):
        """Delete a title's files and forget it.

        exclude names ids this call must never touch.  Deleting a copy now
        follows the other copies of the same episode, so retiring an older
        copy would otherwise reach straight back to the replacement that just
        superseded it and delete that too.

        Returns (paths removed, bytes reclaimed).  Every path is re-validated
        against the media roots before it is touched, so a tampered index
        cannot be used to reach outside them, and a path that fails that check
        is left alone rather than being guessed at.
        """
        removed = []
        freed = 0
        directories = set()

        keep = {str(item) for item in exclude}
        for related in self.related_vids(vid, exclude=keep):
            if related in keep:
                continue
            record = self.get(related) or {}

            for key in ("path", "variant_path"):
                target = record.get(key)
                if not target:
                    continue
                # A variant lives outside the media roots, in the cache, so it
                # is checked against its own directory instead.
                if key == "variant_path":
                    path = self._inside(target, self.cfg.variant_dir)
                else:
                    path = self.safe_path(target)
                if path is None or not path.is_file():
                    continue
                try:
                    size = path.stat().st_size
                    path.unlink()
                except OSError as exc:
                    log.error("could not delete %s: %s", path, exc)
                    continue
                freed += size
                removed.append(str(path))
                directories.add(path.parent)
                self.forget_probe(path)

            for track in record.get("subtitles") or []:
                name = str(track.get("file") or "")
                if not name or "/" in name or "\\" in name:
                    continue
                path = self._inside(Path(self.cfg.subtitle_dir) / name,
                                    self.cfg.subtitle_dir)
                if path is None or not path.is_file():
                    continue
                try:
                    path.unlink()
                except OSError as exc:
                    log.warning("could not delete subtitle %s: %s", path, exc)
                    continue
                removed.append(str(path))

            with self.index.mutate() as data:
                data["items"].pop(related, None)

        self.index.flush(force=True)
        self._prune_empty_dirs(directories)
        if removed:
            log.warning("deleted %d file(s) on request, reclaimed %d bytes: %s",
                        len(removed), freed, ", ".join(removed[:4]))
        return removed, freed

    def _inside(self, candidate, directory):
        """Resolve candidate and return it only if it really sits in directory."""
        try:
            resolved = Path(os.path.realpath(str(candidate)))
            resolved.relative_to(Path(os.path.realpath(str(directory))))
        except (OSError, ValueError):
            return None
        return resolved

    def _prune_empty_dirs(self, directories):
        """Remove directories left empty, never climbing past a media root."""
        roots = {Path(os.path.realpath(str(root))) for root in self.cfg.media_roots}
        for directory in directories:
            current = Path(os.path.realpath(str(directory)))
            while current not in roots:
                if not any(root in current.parents for root in roots):
                    break
                try:
                    if any(current.iterdir()):
                        break
                    current.rmdir()
                except OSError:
                    break
                log.info("removed empty directory %s", current)
                current = current.parent

    def clear_stale_processing(self):
        """Reset records left mid-flight when the process stopped.

        Only the pipeline sets "processing", it runs one file at a time, and
        nothing is in flight before it starts, so every record still marked
        processing at startup was orphaned by a restart, a crash or an OOM
        kill. Nothing else will ever clear it: _derive_metadata refuses to
        recompute the status of a processing record and scan() refuses to drop
        one even when the file is gone, so a single interrupted remux leaves
        the whole title reading "processing" forever with no work behind it.
        """
        reset = []
        with self.index.mutate() as data:
            for vid, record in data["items"].items():
                if record.get("status") not in (STATUS_PROCESSING, STATUS_QUEUED):
                    continue
                flagged = (record.get("vcodec") or "").lower() in self.cfg.flag_codecs
                if record.get("root") == "library":
                    record["status"] = STATUS_MAY_NOT_PLAY if flagged else STATUS_READY
                else:
                    record["status"] = STATUS_SOURCE
                record["flagged_codec"] = flagged
                record.pop("error", None)
                reset.append(record.get("filename") or vid)
        if reset:
            self.index.flush(force=True)
            log.info("reset %d record(s) left in processing by a restart: %s",
                     len(reset), ", ".join(sorted(reset)[:5]))
        return reset

    def _upsert(self, vid, root_label, rel_parts, absolute, resolve_online):
        existing = self.get(vid) or {}
        try:
            stat = absolute.stat()
        except OSError:
            return
        signature = f"{stat.st_size}:{int(stat.st_mtime)}"
        # An improvement to the filename rules has to reach files that are
        # already indexed, and those never change on disk.
        unchanged = (existing.get("sig") == signature
                     and existing.get("title")
                     and existing.get("parse_gen") == PARSE_GENERATION)

        record = dict(existing)
        record.update({
            "vid": vid,
            "root": root_label,
            "path": str(absolute),
            "rel": "/".join(rel_parts),
            "filename": rel_parts[-1],
            "size": stat.st_size,
            "mtime": int(stat.st_mtime),
            "sig": signature,
        })

        if not unchanged:
            record.update(self._derive_metadata(rel_parts, absolute))
            record["parse_gen"] = PARSE_GENERATION

        probe = self.probe_cached(absolute) or {}
        if probe and "error" not in probe:
            record["duration"] = probe.get("duration", 0)
            record["vcodec"] = probe.get("vcodec", "")
            record["acodec"] = probe.get("acodec", "")
            record["width"] = probe.get("width", 0)
            record["height"] = probe.get("height", 0)
            record["sub_streams"] = probe.get("subs", [])
            record["audio_streams"] = probe.get("audio", [])
            # Container tags only fill gaps left by the filename.
            hints = tags_from_dict(probe.get("tags", {}))
            for key, value in hints.items():
                if key == "series_title" and not record.get("series_title"):
                    record["series_title"] = value
                elif key in ("season", "episode", "year") and record.get(key) in (None, 0):
                    record[key] = value
                elif key == "title" and not record.get("title"):
                    record["title"] = value
        elif probe.get("error"):
            record["probe_error"] = probe["error"]

        # Status: anything still in the download root is an unprocessed source.
        if record.get("status") not in (STATUS_PROCESSING, STATUS_QUEUED, STATUS_FAILED):
            flagged = (record.get("vcodec") or "").lower() in self.cfg.flag_codecs
            if root_label == "library":
                record["status"] = STATUS_MAY_NOT_PLAY if flagged else STATUS_READY
            else:
                record["status"] = STATUS_SOURCE
            record["flagged_codec"] = flagged

        self._apply_override(record)

        if resolve_online and self.resolver is not None:
            self._resolve_art(record)

        self.put(vid, record)

    def _derive_metadata(self, rel_parts, absolute):
        parsed = parse_media_path(rel_parts)
        nfo = read_nfo(absolute)

        title = parsed.title
        series_title = parsed.title if parsed.kind == "series" else ""
        if nfo.get("series_title"):
            series_title = nfo["series_title"]
        if nfo.get("title") and parsed.kind != "series":
            title = nfo["title"]

        return {
            "kind": parsed.kind,
            "title": title,
            "series_title": series_title or (title if parsed.kind == "series" else ""),
            "episode_title": parsed.episode_title or (nfo.get("title", "") if parsed.kind == "series" else ""),
            "year": nfo.get("year") or parsed.year,
            "season": nfo.get("season") if nfo.get("season") is not None else parsed.season,
            "episode": nfo.get("episode") if nfo.get("episode") is not None else parsed.episode,
            "episode_end": parsed.episode_end,
            "confidence": parsed.confidence,
            "parse_reasons": parsed.reasons[:6],
            "alts": parsed.alts[:4],
            "imdb_id": nfo.get("imdb_id"),
        }

    def _apply_override(self, record):
        with self.overrides.mutate() as data:
            override = data.get(record["vid"]) or data.get(record.get("rel", ""))
        if not override:
            return
        for field in ("kind", "title", "series_title", "episode_title",
                      "year", "season", "episode", "imdb_id"):
            if override.get(field) not in (None, ""):
                record[field] = override[field]
        record["confidence"] = 1.0
        record["overridden"] = True

    def _resolve_art(self, record):
        kind = record.get("kind")
        if kind == "series":
            name = record.get("series_title") or record.get("title")
            entry = self.resolver.resolve("series", name, alts=record.get("alts") or ())
        elif kind == "movie":
            entry = self.resolver.resolve(
                "movie", record.get("title"), year=record.get("year"),
                alts=record.get("alts") or (), imdb_id=record.get("imdb_id"))
        else:
            return
        if not entry or entry.get("status") != "ok":
            record["poster"] = None
            return
        record["poster"] = entry.get("poster")
        record["canonical_title"] = entry.get("title")
        record["overview"] = entry.get("overview", "")
        if entry.get("year") and not record.get("year"):
            record["year"] = entry["year"]

    # -- overrides ----------------------------------------------------------
    def set_override(self, vid, fields):
        allowed = {"kind", "title", "series_title", "episode_title",
                   "year", "season", "episode", "imdb_id"}
        clean = {}
        for key, value in (fields or {}).items():
            if key not in allowed:
                continue
            if key in ("year", "season", "episode"):
                try:
                    clean[key] = int(value)
                except (TypeError, ValueError):
                    continue
            elif key == "kind":
                if value in ("series", "movie"):
                    clean[key] = value
            else:
                clean[key] = str(value)[:200]
        if not clean:
            return None
        with self.overrides.mutate() as data:
            data[vid] = clean
        self.overrides.flush(force=True)

        record = self.get(vid)
        if record:
            self._apply_override(record)
            if self.resolver is not None:
                self._resolve_art(record)
            self.put(vid, record)
        return clean

    def clear_override(self, vid):
        with self.overrides.mutate() as data:
            data.pop(vid, None)
        self.overrides.flush(force=True)

    # -- presentation --------------------------------------------------------
    def display_title(self, record):
        if record.get("overridden"):
            return record.get("series_title") or record.get("title") or record.get("filename")
        return (record.get("canonical_title")
                or record.get("series_title")
                or record.get("title")
                or record.get("filename"))

    # Higher wins when the same title exists twice.
    _ROOT_RANK = {"library": 2, "downloads": 0}
    _STATUS_RANK = {
        STATUS_READY: 3, STATUS_MAY_NOT_PLAY: 2, STATUS_PROCESSING: 1,
        STATUS_QUEUED: 1, STATUS_SOURCE: 0, STATUS_FAILED: 0,
    }

    def _identity(self, record):
        """What makes two files the same title, for de-duplication."""
        kind = record.get("kind")
        if kind == "series" and record.get("episode") is not None:
            name = (record.get("canonical_title") or record.get("series_title")
                    or record.get("title") or "")
            return ("series", normalize_key(name), record.get("season") or 1,
                    record.get("episode"), record.get("episode_end"))
        if kind == "movie":
            name = (record.get("canonical_title") or record.get("title") or "")
            return ("movie", normalize_key(name), record.get("year"))
        return ("unknown", record["vid"])

    @staticmethod
    def _identity_is_specific(identity):
        """Whether an identity really names a title, rather than a gap.

        A record whose title did not parse yields ("movie", "", None) or
        ("series", "", 1, 1, None) - and every other such record yields the
        same thing.  Treating those as the same title would collapse
        unrelated files into one row and, far worse, let deleting one take
        all of them.
        """
        return len(identity) > 1 and identity[0] != "unknown" and bool(identity[1])

    def _rank(self, record):
        """How good a copy this is.  Must be a total order.

        Comparing on score alone left ties - two finished library files of the
        same episode score identically - and the winner was then whichever
        dict iteration reached first, so which copy you saw could change from
        one restart to the next.  Newer wins a tie, on the grounds that the
        copy you most recently chose to download is the one you want, and the
        id settles it after that so the answer is always the same.
        """
        return (self._ROOT_RANK.get(record.get("root"), 0) * 10
                + self._STATUS_RANK.get(record.get("status"), 0),
                record.get("mtime") or 0,
                record.get("vid") or "")

    def visible_items(self):
        """Index entries minus superseded originals and duplicates.

        After a file is remuxed the original usually still exists - always, in
        dry-run mode - so without this every title would be listed twice.
        """
        items = self.all_items()
        best = {}
        for record in items.values():
            replacement = record.get("replaced_by")
            if replacement and replacement in items and replacement != record["vid"]:
                continue                 # a processed copy supersedes this one
            key = self._identity(record)
            if not self._identity_is_specific(key):
                key = ("unknown", record["vid"])   # never merge a gap
            incumbent = best.get(key)
            if incumbent is None or self._rank(record) > self._rank(incumbent):
                best[key] = record
        return best

    def counts(self):
        """Cheap counts for the status poll - avoids building the whole tree."""
        series_keys = set()
        movies = 0
        unsorted_items = 0
        for record in self.visible_items().values():
            if record.get("kind") == "series" and record.get("episode") is not None:
                name = (record.get("canonical_title") or record.get("series_title")
                        or record.get("title") or "")
                series_keys.add(normalize_key(name) or f"vid:{record['vid']}")
            elif record.get("kind") == "movie":
                movies += 1
            else:
                unsorted_items += 1
        return {"series": len(series_keys), "movies": movies,
                "unsorted": unsorted_items}

    def tree(self):
        """The whole library shaped for the UI."""
        series = {}
        movies = []
        unsorted_items = []

        for record in self.visible_items().values():
            kind = record.get("kind")
            if kind == "series" and record.get("episode") is not None:
                name = (record.get("canonical_title") or record.get("series_title")
                        or record.get("title") or "")
                key = normalize_key(name) or f"vid:{record['vid']}"
                bucket = series.setdefault(key, {
                    "key": key,
                    "title": name or record.get("filename"),
                    "poster": record.get("poster"),
                    "year": record.get("year"),
                    "overview": record.get("overview", ""),
                    "seasons": {},
                    "episode_count": 0,
                    "statuses": set(),
                })
                if not bucket["poster"] and record.get("poster"):
                    bucket["poster"] = record["poster"]
                season_no = record.get("season") or 1
                bucket["seasons"].setdefault(season_no, []).append(record)
                bucket["episode_count"] += 1
                bucket["statuses"].add(record.get("status"))
            elif kind == "movie":
                movies.append(record)
            else:
                unsorted_items.append(record)

        series_out = []
        for bucket in series.values():
            seasons = []
            for season_no in sorted(bucket["seasons"]):
                episodes = sorted(
                    bucket["seasons"][season_no],
                    key=lambda r: (r.get("episode") or 0, r.get("filename", "")),
                )
                seasons.append({
                    "season": season_no,
                    "episodes": [self._episode_json(e) for e in episodes],
                })
            statuses = bucket["statuses"]
            if STATUS_PROCESSING in statuses or STATUS_QUEUED in statuses:
                status = STATUS_PROCESSING
            elif statuses == {STATUS_MAY_NOT_PLAY}:
                status = STATUS_MAY_NOT_PLAY
            elif STATUS_FAILED in statuses:
                status = STATUS_FAILED
            else:
                status = STATUS_READY
            series_out.append({
                "key": bucket["key"],
                "kind": "series",
                "title": bucket["title"],
                "year": bucket["year"],
                "poster": bucket["poster"],
                "overview": bucket["overview"],
                "episode_count": bucket["episode_count"],
                "season_count": len(seasons),
                "status": status,
                "seasons": seasons,
            })
        series_out.sort(key=lambda s: normalize_key(s["title"]))

        movies_out = sorted(
            (self._movie_json(m) for m in movies),
            key=lambda m: normalize_key(m["title"]),
        )
        unsorted_out = sorted(
            (self._unsorted_json(u) for u in unsorted_items),
            key=lambda u: u["filename"].lower(),
        )
        return {
            "series": series_out,
            "movies": movies_out,
            "unsorted": unsorted_out,
            "counts": {
                "series": len(series_out),
                "movies": len(movies_out),
                "unsorted": len(unsorted_out),
            },
        }

    def _common_json(self, record):
        return {
            "vid": record["vid"],
            "status": record.get("status", STATUS_READY),
            "duration": record.get("duration", 0),
            "size": record.get("size", 0),
            "vcodec": record.get("vcodec", ""),
            "height": record.get("height", 0),
            "audio_delay_ms": record.get("audio_delay_ms", 0),
            "confidence": record.get("confidence", 0),
            "filename": record.get("filename", ""),
        }

    def _episode_json(self, record):
        data = self._common_json(record)
        data.update({
            "season": record.get("season") or 1,
            "episode": record.get("episode"),
            "episode_end": record.get("episode_end"),
            "episode_title": record.get("episode_title", ""),
            "title": record.get("episode_title") or f"Episode {record.get('episode')}",
        })
        return data

    def _movie_json(self, record):
        data = self._common_json(record)
        data.update({
            "kind": "movie",
            "title": self.display_title(record),
            "year": record.get("year"),
            "poster": record.get("poster"),
            "overview": record.get("overview", ""),
        })
        return data

    def _unsorted_json(self, record):
        data = self._common_json(record)
        data.update({
            "kind": "unknown",
            "title": record.get("title") or record.get("filename", ""),
            "rel": record.get("rel", ""),
            "reasons": record.get("parse_reasons", []),
        })
        return data

    def flush(self):
        self.index.flush(force=True)
        self.overrides.flush(force=True)
        self.probe_cache.flush(force=True)
