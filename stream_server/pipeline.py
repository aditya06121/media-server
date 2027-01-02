"""The processing pipeline.

One worker thread, one job at a time, at low CPU and IO priority.

Deletion safety, in order:
  * Subtitles are saved before anything else happens to a file.
  * Every output is verified with ffprobe (streams present, duration matches).
  * A torrent is removed, with its data, ONLY when every video it contains has
    been verified.  One failure anywhere in the group means nothing is deleted.
  * dry_run (on by default) logs every deletion instead of performing it.
  * Files that no torrent owns are never deleted unless delete_orphans is on.
"""

import errno
import logging
import os
import queue
import shutil
import re
import threading
import time
from pathlib import Path

from . import library, media, subs
from .library import (STATUS_FAILED, STATUS_MAY_NOT_PLAY, STATUS_PROCESSING,
                      STATUS_READY)
from .media import MediaError
from .parse import VIDEO_EXTS
from .qbt import QbtError
from .store import JsonStore

log = logging.getLogger("pipeline")

FILE_PENDING = "pending"
FILE_DONE = "done"
FILE_FLAGGED = "flagged"       # verified, but the codec may not play
FILE_FAILED = "failed"

GROUP_ACTIVE = "active"
GROUP_COMPLETE = "complete"
GROUP_CLEANED = "cleaned"
GROUP_RETAINED = "retained"    # finished but deliberately not deleted

_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MAX_NAME = 120


def safe_component(text, fallback="untitled"):
    """Make one path component out of arbitrary text."""
    text = _UNSAFE_NAME.sub(" ", str(text or ""))
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        text = fallback
    return text[:_MAX_NAME].strip(" .") or fallback


class Pipeline(threading.Thread):
    def __init__(self, cfg, lib, client, resolver=None):
        super().__init__(name="pipeline", daemon=True)
        self.cfg = cfg
        self.lib = lib
        self.client = client
        self.resolver = resolver
        self.state = JsonStore(cfg.state_dir / "jobs.json",
                               default={"groups": {}, "done": {}},
                               min_interval=5.0)
        self.requests = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.current = None
        self.last_poll = 0.0
        self.last_error = None
        self.scan_generation = 0
        # Probed once: the status endpoint is polled every few seconds by every
        # open page, and this touches the filesystem.
        self.subliminal_path = subs.subliminal_available(cfg)
        # A restart during a remux leaves the record saying "processing" with
        # no worker behind it, and nothing downstream will ever clear it.
        self.lib.clear_stale_processing()
        self._sweep_part_files()

    def _sweep_part_files(self):
        """Delete temp files left behind by a remux that never finished.

        A remux writes to ".<name>.part" and only then replaces the real file.
        Killed in between - a restart, an OOM, a power cut - that temp file is
        left for good, roughly the size of an episode each time, and nothing
        ever looks at it again.  No worker exists yet at this point, so every
        .part file in the output tree is by definition abandoned.
        """
        freed = 0
        count = 0
        for root in (self.cfg.library_root, self.cfg.variant_dir):
            if not root or not os.path.isdir(root):
                continue
            for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
                for name in filenames:
                    if not (name.startswith(".") and name.endswith(".part")):
                        continue
                    path = os.path.join(dirpath, name)
                    try:
                        size = os.path.getsize(path)
                        os.unlink(path)
                    except OSError as exc:
                        log.warning("could not remove stale %s: %s", name, exc)
                        continue
                    freed += size
                    count += 1
        if count:
            log.warning("removed %d abandoned temp file(s), reclaimed %s",
                        count, media.human_bytes(freed))

    # -- public API --------------------------------------------------------
    def stop(self):
        self._stop.set()

    def request_rescan(self):
        self.requests.put({"kind": "rescan"})

    def request_shift(self, vid, delay_ms):
        self.requests.put({"kind": "audio", "vid": vid,
                           "delay_ms": int(delay_ms), "track": None})

    def request_audio_track(self, vid, track):
        """Switch which audio track plays.  None keeps the current delay."""
        self.requests.put({"kind": "audio", "vid": vid,
                           "delay_ms": None, "track": int(track)})

    def request_subs(self, vid):
        self.requests.put({"kind": "subs", "vid": vid})

    def status(self):
        with self.state.mutate() as data:
            groups = data["groups"]
            pending = sum(
                1 for group in groups.values()
                for entry in group.get("files", {}).values()
                if entry.get("status") == FILE_PENDING
            )
            group_states = {}
            for group in groups.values():
                group_states[group.get("state", GROUP_ACTIVE)] = \
                    group_states.get(group.get("state", GROUP_ACTIVE), 0) + 1
        available = media.free_bytes(self.cfg.library_root)
        return {
            "current": self.current,
            "pending": pending,
            "groups": group_states,
            "dry_run": self.cfg.dry_run,
            "last_poll": self.last_poll,
            "last_error": self.last_error,
            "free_bytes": available,
            "free_human": media.human_bytes(available),
            "qbt": {
                "enabled": self.cfg.qbt_enabled,
                "app_version": getattr(self.client, "app_version", None),
                "api_version": getattr(self.client, "api_version", None),
            },
            "subliminal": bool(self.subliminal_path),
        }

    # -- main loop ----------------------------------------------------------
    def run(self):
        log.info("pipeline started (dry_run=%s)", self.cfg.dry_run)
        try:
            self.client.versions()
        except (QbtError, Exception) as exc:   # noqa: BLE001 - startup probe only
            log.warning("could not read qBittorrent version: %s", exc)

        # First pass: index whatever is already on disk.
        self._safe(self._rescan_library)
        if self._safe(self._reconsider_retained):
            self._safe(self._review_groups)

        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                log.exception("unexpected error in pipeline loop")
                time.sleep(5)
        log.info("pipeline stopped")

    def _tick(self):
        # Explicit user requests jump the queue.
        try:
            request = self.requests.get_nowait()
        except queue.Empty:
            request = None
        if request:
            if request["kind"] == "audio":
                self._safe(self._do_audio_variant, request["vid"],
                           request.get("track"), request.get("delay_ms"))
            elif request["kind"] == "subs":
                self._safe(self._do_subs, request["vid"])
            elif request["kind"] == "rescan":
                self._safe(self._discover)
                self._safe(self._rescan_library)
            return

        if time.monotonic() - self.last_poll >= self.cfg.poll_interval:
            self.last_poll = time.monotonic()
            self._safe(self._discover)
            # Review every poll, not only after a conversion.  A group can
            # become fully accounted for without this run converting
            # anything - every file in it was already done, so registration
            # settles it on the spot - and then there is no conversion to
            # hang the review off.  Those groups would stay active forever
            # and their redundant originals would never be reclaimed.
            self._safe(self._review_groups)

        job = self._next_pending()
        if job:
            self._safe(self._process_file, *job)
            self._safe(self._review_groups)
            return

        self._stop.wait(1.0)

    def _safe(self, func, *args):
        try:
            return func(*args)
        except Exception as exc:          # noqa: BLE001 - worker must stay alive
            self.last_error = f"{func.__name__}: {exc}"
            log.exception("%s failed", func.__name__)
            return None

    # -- discovery ----------------------------------------------------------
    def _torrent_snapshot(self):
        """(complete torrents, paths owned by incomplete torrents)."""
        try:
            torrents = self.client.torrents()
        except QbtError as exc:
            log.warning("qBittorrent unavailable: %s", exc)
            self.last_error = str(exc)
            return [], set()
        complete, busy = [], set()
        for torrent in torrents:
            content = torrent.get("content_path") or torrent.get("save_path") or ""
            if torrent.get("progress", 0) >= 1.0:
                complete.append(torrent)
            elif content:
                busy.add(os.path.realpath(content))
        return complete, busy

    def _videos_under(self, root):
        """Video files at or under a path, applying the size and junk filters."""
        root = Path(root)
        found = []
        if root.is_file():
            if root.suffix.lower() in VIDEO_EXTS:
                try:
                    if root.stat().st_size >= self.cfg.min_video_bytes:
                        found.append(root)
                except OSError:
                    pass
            return found
        if not root.is_dir():
            return found
        for rel_parts, absolute in self.lib.iter_video_files(root):
            found.append(absolute)
        return found

    def _is_quiet(self, path):
        """A file must be untouched for quiet_seconds before it is processed."""
        try:
            age = time.time() - os.path.getmtime(path)
        except OSError:
            return False
        return age >= self.cfg.quiet_seconds

    def _discover(self):
        complete, busy = self._torrent_snapshot()
        owned = set()

        for torrent in complete:
            torrent_hash = torrent.get("hash") or ""
            content = torrent.get("content_path") or ""
            if not torrent_hash or not content:
                continue
            videos = self._videos_under(content)
            for video in videos:
                owned.add(os.path.realpath(video))
            if not videos:
                continue
            self._register_group(
                group_id=f"torrent:{torrent_hash}",
                kind="torrent",
                name=torrent.get("name") or content,
                torrent_hash=torrent_hash,
                files=videos,
            )

        # Orphans: files in the download root that no torrent accounts for.
        orphans = []
        for absolute in self._videos_under(self.cfg.download_root):
            real = os.path.realpath(absolute)
            if real in owned or real in busy:
                continue
            if any(real.startswith(b + os.sep) for b in busy):
                continue
            # When finished files are written into the download folder, the
            # pipeline's own output is sitting in the place it looks for work.
            # Without this it would convert it again, and again, forever.
            if self._is_produced(absolute):
                continue
            orphans.append(absolute)
        for orphan in orphans:
            self._register_group(
                group_id=f"orphan:{library.make_vid('orphan', str(orphan))}",
                kind="orphan",
                name=Path(orphan).name,
                torrent_hash=None,
                files=[orphan],
            )

    @staticmethod
    def _same_file(first, second):
        try:
            return os.path.realpath(str(first)) == os.path.realpath(str(second))
        except OSError:
            return str(first) == str(second)

    def _is_produced(self, path):
        """Whether this file is one the pipeline made."""
        vid = self.lib.vid_for(path)
        if not vid:
            return False
        return bool((self.lib.get(vid) or {}).get("produced"))

    @staticmethod
    def _signature(path):
        """Size and mtime, so a replaced file is not mistaken for the old one."""
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return [stat.st_size, int(stat.st_mtime)]

    def _record_done(self, source_path, output_path):
        """Remember that this exact file has already been converted.

        Group membership cannot carry this.  A torrent group is removed from
        qBittorrent once its files are converted, after which the very same
        files are no longer owned by any torrent - so discovery sees them as
        orphans and registers them under a brand new group id, with no trace
        of the work already done, and converts every one of them a second
        time.  Keying on the path survives that.
        """
        signature = self._signature(source_path)
        if signature is None:
            return
        try:
            key = os.path.realpath(str(source_path))
        except OSError:
            key = str(source_path)
        with self.state.mutate() as data:
            data.setdefault("done", {})[key] = {
                "output": str(output_path),
                "sig": signature,
                "at": time.time(),
            }

    def _recorded_output(self, path):
        """The output recorded for this path, if it is still on disk.

        Unlike _already_done this does not compare the source's size and
        mtime, because it is for the case where the source is gone and has
        neither.
        """
        try:
            key = os.path.realpath(str(path))
        except OSError:
            key = str(path)
        with self.state.mutate() as data:
            entry = (data.get("done") or {}).get(key)
        output = (entry or {}).get("output")
        if output and os.path.exists(output):
            return output
        return None

    def _already_done(self, path):
        """The output this file was already converted into, or None.

        Only counts when the output is still on disk and the source has not
        changed since - a re-downloaded file deserves to be converted again.
        """
        try:
            key = os.path.realpath(str(path))
        except OSError:
            key = str(path)
        with self.state.mutate() as data:
            entry = (data.get("done") or {}).get(key)
        if not entry:
            return None
        output = entry.get("output")
        if not output or not os.path.exists(output):
            return None
        if entry.get("sig") != self._signature(path):
            return None
        return output

    def _register_group(self, group_id, kind, name, torrent_hash, files):
        with self.state.mutate() as data:
            group = data["groups"].setdefault(group_id, {
                "id": group_id,
                "kind": kind,
                "name": name,
                "hash": torrent_hash,
                "files": {},
                "state": GROUP_ACTIVE,
                "created": time.time(),
            })
            if group.get("state") in (GROUP_CLEANED, GROUP_RETAINED):
                return
            fresh = [str(path) for path in files
                     if str(path) not in group["files"]]
        if not fresh:
            return
        # Outside the lock: _already_done takes it too.
        settled = {key: self._already_done(key) for key in fresh}
        with self.state.mutate() as data:
            group = data["groups"].get(group_id)
            if group is None or group.get("state") in (GROUP_CLEANED,
                                                       GROUP_RETAINED):
                return
            for key in fresh:
                if key in group["files"]:
                    continue
                output = settled.get(key)
                if output:
                    group["files"][key] = {
                        "status": FILE_DONE,
                        "output": output,
                        "out_vid": self.lib.vid_for(output),
                        "reason": "already converted",
                        "updated": time.time(),
                    }
                    log.info("%s was already converted; not doing it again",
                             Path(key).name)
                    continue
                group["files"][key] = {"status": FILE_PENDING}
                log.info("queued %s (%s)", Path(key).name, name)

    def _next_pending(self):
        """The next (group_id, path) to work on, or None.

        A file held back for want of disk space is skipped rather than
        returned over and over.  It used to be returned every time, so one
        file too big for the remaining space stopped the queue dead - even
        though further down it sat work that needed no space at all, and in
        fact would have freed some.  That is how three seasons filled the
        card: the first unconvertible episode blocked the six behind it whose
        originals were waiting to be reclaimed.
        """
        now = time.time()
        with self.state.mutate() as data:
            for group_id, group in data["groups"].items():
                if group.get("state") != GROUP_ACTIVE:
                    continue
                for path, entry in group["files"].items():
                    if entry.get("status") != FILE_PENDING:
                        continue
                    if (entry.get("blocked_until") or 0) > now:
                        continue
                    return group_id, path
        return None

    def _set_file(self, group_id, path, **fields):
        with self.state.mutate() as data:
            group = data["groups"].get(group_id)
            if not group:
                return
            entry = group["files"].setdefault(path, {})
            entry.update(fields)
            entry["updated"] = time.time()

    # -- processing -----------------------------------------------------------
    def _dest_for(self, source, record, suffix=".mp4"):
        """Where a settled file belongs inside the library.

        The suffix is the caller's because a file that is not being rewritten
        keeps its own container: there is nothing to convert it to.
        """
        kind = record.get("kind")
        title = safe_component(
            record.get("canonical_title") or record.get("series_title")
            or record.get("title") or Path(source).stem)
        if kind == "series" and record.get("episode") is not None:
            season = int(record.get("season") or 1)
            episode = int(record["episode"])
            tag = f"S{season:02d}E{episode:02d}"
            if record.get("episode_end"):
                tag += f"E{int(record['episode_end']):02d}"
            episode_title = record.get("episode_title") or ""
            stem = f"{title} - {tag}"
            if episode_title:
                stem += f" - {safe_component(episode_title)}"
            return self.cfg.library_root / title / f"Season {season:02d}" / f"{safe_component(stem)}{suffix}"
        if kind == "movie":
            year = record.get("year")
            folder = f"{title} ({year})" if year else title
            folder = safe_component(folder)
            return self.cfg.library_root / folder / f"{folder}{suffix}"
        return (self.cfg.library_root / "_unsorted"
                / f"{safe_component(Path(source).stem)}{suffix}")

    def _process_file(self, group_id, source_path):
        source = Path(source_path)
        if not source.is_file():
            # Gone, but already converted: the same file can be queued in two
            # groups, and whichever ran first had its original cleaned up.
            # Calling that a failure retires the whole group as broken and
            # reports work that in fact succeeded as work that did not.
            settled = self._recorded_output(source_path)
            if settled:
                self._set_file(group_id, source_path, status=FILE_DONE,
                               output=settled,
                               out_vid=self.lib.vid_for(settled),
                               reason="already converted", blocked_until=0)
                log.info("%s was already converted and cleaned up", source.name)
                return
            log.info("%s vanished before processing", source.name)
            self._set_file(group_id, source_path, status=FILE_FAILED, reason="source vanished")
            return
        if not self._is_quiet(source):
            log.debug("%s is still being written, leaving it for now", source.name)
            return

        self.current = {"file": source.name, "stage": "probing", "started": time.time()}
        try:
            self._do_process(group_id, source)
        finally:
            self.current = None

    def _do_process(self, group_id, source):
        source_path = str(source)
        cfg = self.cfg

        # 1. Probe the source.
        try:
            info = media.probe(source, cfg.ffprobe)
        except MediaError as exc:
            log.error("cannot probe %s: %s", source.name, exc)
            self._set_file(group_id, source_path, status=FILE_FAILED, reason=f"probe failed: {exc}")
            return
        if not info.has_video():
            self._set_file(group_id, source_path, status=FILE_FAILED, reason="no video stream")
            return

        # Index it so we know what to call the output.
        vid = self._index_source(source)
        record = self.lib.get(vid) or {}
        # The video stream is never re-encoded, and browsers demux Matroska
        # quite happily, so the container on its own is no reason to rewrite
        # anything.  Audio they cannot decode is the only reason left - and
        # that decision also settles the name, because a file that is not
        # being rewritten keeps the container it arrived in.
        convert = media.needs_conversion(info)
        dest = self._dest_for(source, record,
                              ".mp4" if convert else source.suffix.lower())

        # 2. Subtitles first.  Nothing is ever deleted while it holds the only
        #    copy of its subtitles.
        self.current = {"file": source.name, "stage": "subtitles", "started": time.time()}
        slug = vid
        try:
            tracks, skipped = subs.collect(source, info, cfg.subtitle_dir, slug, cfg)
            if tracks:
                log.info("saved %d subtitle track(s) for %s", len(tracks), source.name)
        except Exception as exc:            # noqa: BLE001
            log.warning("subtitle collection failed for %s: %s", source.name, exc)
            tracks, skipped = [], []
        self.lib.put(vid, subtitles=tracks, subtitles_skipped=skipped)

        # 2a-bis. Already converted, through some other group.
        #     Registration consults the done map, but only for files it is
        #     adding; an entry already sitting at pending is never looked at
        #     again.  A file can be queued in one group and converted in
        #     another - a torrent removed from qBittorrent mid-run leaves its
        #     files unowned, so they are registered again as orphans while
        #     the torrent group is still working through them - and it would
        #     then be converted a second time, for nothing.
        settled = self._already_done(source_path)
        if settled and not self._same_file(settled, source_path):
            out_vid = self.lib.vid_for(settled)
            self._set_file(group_id, source_path, status=FILE_DONE,
                           output=settled, out_vid=out_vid,
                           reason="already converted")
            log.info("%s was already converted; not doing it again",
                     source.name)
            return

        # 2b. Already where it belongs.  This happens when finished files are
        #     written into the download folder: the output path and the source
        #     path are the same file.  Remuxing would write it through a temp
        #     file and then replace itself, and - far worse - cleanup would
        #     then delete the very file it had just produced.
        if self._same_file(dest, source):
            flagged = (info.video_codec or "").lower() in cfg.flag_codecs
            out_vid = self._index_output(source, record, tracks, flagged)
            self._set_file(group_id, source_path,
                           status=FILE_FLAGGED if flagged else FILE_DONE,
                           output=source_path, out_vid=out_vid,
                           reason="already in place")
            self._record_done(source_path, source_path)
            log.info("%s is already where it belongs; left alone", source.name)
            return

        # 2c. Nothing here needs rewriting, so move it instead of writing it
        #     again.  A rename on one filesystem is instant and costs no
        #     space, where the rewrite it replaces read and wrote the whole
        #     file and needed room for both copies at once.  The file still
        #     lands in the library under its proper name, which is what makes
        #     it playable and keeps there being exactly one copy.
        if not convert:
            flagged = (info.video_codec or "").lower() in cfg.flag_codecs
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(source, dest)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    log.error("could not move %s into place: %s", source.name, exc)
                    self._set_file(group_id, source_path, status=FILE_FAILED,
                                   reason=f"move failed: {exc}")
                    self.lib.put(vid, status=STATUS_FAILED, error=str(exc)[:300])
                    return
                # Different filesystems: there is no rename to be had, so it
                # is a copy after all.  Rare, and worth saying out loud.
                log.info("%s crosses a filesystem boundary; copying instead",
                         source.name)
                try:
                    shutil.move(str(source), str(dest))
                except (OSError, shutil.Error) as move_exc:
                    log.error("could not move %s into place: %s",
                              source.name, move_exc)
                    self._set_file(group_id, source_path, status=FILE_FAILED,
                                   reason=f"move failed: {move_exc}")
                    self.lib.put(vid, status=STATUS_FAILED,
                                 error=str(move_exc)[:300])
                    return
            log.info("%s needs no conversion; moved to %s", source.name, dest.name)

            out_vid = self._index_output(dest, record, tracks, flagged)
            self._retire_superseded(out_vid, dest)
            self._set_file(group_id, source_path,
                           status=FILE_FLAGGED if flagged else FILE_DONE,
                           output=str(dest), out_vid=out_vid, reason="",
                           moved=True, blocked_until=0)
            self.lib.put(vid, status=STATUS_MAY_NOT_PLAY if flagged else STATUS_READY,
                         replaced_by=out_vid)
            self._record_done(source_path, str(dest))
            return

        # 3. Disk space.
        ok, available, required = media.have_space_for(info.size, dest.parent, cfg)
        if not ok:
            reason = (f"not enough space: {media.human_bytes(available)} free, "
                      f"{media.human_bytes(required)} required")
            log.error("%s: %s", source.name, reason)
            # Held back, not failed: it is waiting for room, which finishing
            # something else may well provide.  Stand it down for a while so
            # the rest of the queue can run - some of which needs no space.
            self._set_file(group_id, source_path, status=FILE_PENDING,
                           reason=reason, blocked_until=time.time() + 600)
            self.last_error = reason
            return

        # 4. Remux.
        flagged = (info.video_codec or "").lower() in cfg.flag_codecs
        self.lib.put(vid, status=STATUS_PROCESSING)
        self.current = {"file": source.name, "stage": "remuxing", "started": time.time()}
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.with_name(f".{dest.name}.part")
        try:
            command = media.build_remux_command(source, tmp_dest, info, cfg)
            log.info("remuxing %s -> %s", source.name, dest.name)
            media.run(command, timeout=6 * 3600, nice_level=cfg.nice)
        except MediaError as exc:
            tmp_dest.unlink(missing_ok=True)
            log.error("remux of %s failed: %s", source.name, exc)
            self._set_file(group_id, source_path, status=FILE_FAILED, reason=f"remux failed: {exc}")
            self.lib.put(vid, status=STATUS_FAILED, error=str(exc)[:300])
            return

        # 5. Verify before anything is trusted.
        self.current = {"file": source.name, "stage": "verifying", "started": time.time()}
        ok, reason = media.verify_output(info, tmp_dest, cfg)
        if not ok:
            log.error("verification of %s failed: %s", dest.name, reason)
            tmp_dest.unlink(missing_ok=True)
            self._set_file(group_id, source_path, status=FILE_FAILED,
                           reason=f"verification failed: {reason}")
            self.lib.put(vid, status=STATUS_FAILED, error=reason[:300])
            return

        os.replace(tmp_dest, dest)
        log.info("verified %s (%s)", dest.name, media.human_bytes(dest.stat().st_size))

        # The output is a new file in the library root; index it under its own
        # id and point the old record at it.
        out_vid = self._index_output(dest, record, tracks, flagged)
        self._retire_superseded(out_vid, dest)
        self._set_file(group_id, source_path,
                       status=FILE_FLAGGED if flagged else FILE_DONE,
                       output=str(dest), out_vid=out_vid, reason="",
                       blocked_until=0)
        self.lib.put(vid, status=STATUS_MAY_NOT_PLAY if flagged else STATUS_READY,
                     replaced_by=out_vid)
        self._record_done(source_path, dest)

    def _retire_superseded(self, out_vid, dest):
        """Delete an older copy of the same episode this output replaces.

        Output names carry the episode title when the filename gave one, so
        two rips of one episode land on two different paths and both survive -
        the grid collapses them into a single row and only ever hands out the
        winner, leaving the other on disk with no way to reach it.  Rather
        than flatten the names, which are worth having, the new copy retires
        the old one.

        This runs only after the new output has been verified and moved into
        place, so a failed conversion can never cost you the copy you had.
        """
        superseded = self.lib.duplicate_outputs(out_vid)
        if not superseded:
            return
        # The replacement and anything it was made from are off limits.
        spare = set(self.lib.related_vids(out_vid, exclude=superseded))
        spare.add(out_vid)
        for other in superseded:
            record = self.lib.get(other) or {}
            path = record.get("path")
            if not path or self._same_file(path, dest):
                continue
            removed, freed = self.lib.delete(other, exclude=spare)
            if removed:
                log.warning("replaced an older copy of %s, reclaimed %s",
                            Path(dest).name, media.human_bytes(freed))

    def _index_source(self, source):
        """Make sure a source file has an index entry, and return its vid."""
        vid = self.lib.vid_for(source)
        if vid is None:
            # Outside both roots: fall back to the old naming so the file can
            # still be tracked rather than silently skipped.
            vid = library.make_vid("downloads", Path(source).name)
        if not self.lib.get(vid):
            self.lib.scan(resolve_online=bool(self.resolver))
        return vid

    def _index_output(self, dest, source_record, tracks, flagged):
        rel = Path(dest).relative_to(self.cfg.library_root)
        vid = self.lib.vid_for(dest) or library.make_vid(
            "library", str(rel).replace(os.sep, "/"))
        stat = dest.stat()
        fields = {
            "vid": vid,
            "root": "library",
            # Marks this as something the pipeline made, so discovery will not
            # pick it up as work when it lands in the download folder.
            "produced": True,
            "path": str(dest),
            "rel": str(rel).replace(os.sep, "/"),
            "filename": dest.name,
            "size": stat.st_size,
            "mtime": int(stat.st_mtime),
            "sig": f"{stat.st_size}:{int(stat.st_mtime)}",
            "status": STATUS_MAY_NOT_PLAY if flagged else STATUS_READY,
            "flagged_codec": flagged,
            "subtitles": tracks,
        }
        for field in ("kind", "title", "series_title", "episode_title", "year",
                      "season", "episode", "episode_end", "canonical_title",
                      "poster", "overview", "confidence", "imdb_id", "alts",
                      "parse_reasons"):
            if field in source_record:
                fields[field] = source_record[field]

        # Describe the file we actually produced, not the source: the UI needs
        # its duration, and its codec decides the "may not play" label.
        self.lib.forget_probe(dest)
        probe = self.lib.probe_cached(dest) or {}
        if "error" not in probe:
            fields.update({
                "duration": probe.get("duration", 0),
                "vcodec": probe.get("vcodec", ""),
                "acodec": probe.get("acodec", ""),
                "width": probe.get("width", 0),
                "height": probe.get("height", 0),
                "sub_streams": probe.get("subs", []),
                "audio_streams": self._merge_audio_titles(probe, source_record),
            })
        self.lib.put(vid, fields)
        return vid

    @staticmethod
    def _merge_audio_titles(probe, source_record):
        """Audio tracks for the output, with their names taken from the source.

        MP4 cannot carry a per-track title: ffmpeg's mov muxer drops it even
        when it is given explicitly, so re-probing the output can never get
        "Commentary" or "Director's cut" back.  The language tag does survive.
        Codec and channel counts have to come from the output, because tracks
        may have been converted on the way in, so the two are merged by
        position - which is the order they were mapped in.
        """
        # Copied, not mutated: this dict is the shared probe cache entry.
        out_audio = [dict(stream) for stream in probe.get("audio") or []]
        src_audio = source_record.get("audio_streams") or []
        for position, stream in enumerate(out_audio):
            if not stream.get("title") and position < len(src_audio):
                stream["title"] = src_audio[position].get("title", "")
            if not stream.get("lang") and position < len(src_audio):
                stream["lang"] = src_audio[position].get("lang", "")
        return out_audio

    # -- group review and the only destructive step ----------------------------
    def _reconsider_retained(self):
        """Re-open groups held back only by a setting that has since changed.

        Reviewing is one-shot: once a group is retained it is never looked at
        again.  That is right for a reason that is a fact about the files - a
        conversion failed, an output went missing - but wrong for one that is
        only a setting, because turning dry run off would otherwise leave
        every original already converted sitting there for good, with no way
        back short of deleting jobs.json by hand.
        """
        reopen = set()
        if not self.cfg.dry_run:
            reopen.add("dry run")
        if self.cfg.delete_orphans:
            reopen.add("orphan retention")
        if not reopen:
            return 0

        names = []
        with self.state.mutate() as data:
            for group_id, group in data["groups"].items():
                if group.get("state") != GROUP_RETAINED:
                    continue
                if group.get("note") not in reopen:
                    continue
                group["state"] = GROUP_ACTIVE
                group["note"] = ""
                names.append(group.get("name") or group_id)
        if names:
            self.state.flush(force=True)
            log.warning("reviewing %d group(s) again: they were only kept back "
                        "by a setting that has since changed (%s)",
                        len(names), ", ".join(sorted(names)[:4]))
        return len(names)

    def _review_groups(self):
        with self.state.mutate() as data:
            group_ids = [
                gid for gid, group in data["groups"].items()
                if group.get("state") == GROUP_ACTIVE
            ]
        for group_id in group_ids:
            self._review_group(group_id)

    def _review_group(self, group_id):
        with self.state.mutate() as data:
            group = data["groups"].get(group_id)
            if not group or group.get("state") != GROUP_ACTIVE:
                return
            files = dict(group["files"])
            kind = group.get("kind")
            name = group.get("name")
            torrent_hash = group.get("hash")

        if not files:
            return
        statuses = [entry.get("status") for entry in files.values()]
        if any(status == FILE_PENDING for status in statuses):
            return                      # still work to do

        failures = [path for path, entry in files.items()
                    if entry.get("status") == FILE_FAILED]
        if failures:
            log.warning("group %r has %d failed file(s); nothing will be deleted",
                        name, len(failures))
            self._mark_group(group_id, GROUP_RETAINED,
                             note=f"{len(failures)} file(s) failed")
            return

        # Every file verified.  Re-check the outputs really exist before the
        # originals are considered expendable.
        missing = []
        for path, entry in files.items():
            output = entry.get("output")
            try:
                if output and os.path.getsize(output) > 0:
                    continue
            except OSError:
                pass
            # The output may simply have moved - a migration that changes
            # library_root relocates it, and the recorded path then points at
            # where it used to be.  The index is what tracks where a file is
            # now, so ask it before declaring the output gone and keeping
            # originals that are in fact safely converted.
            out_vid = entry.get("out_vid")
            relocated = self.lib.path_for(out_vid) if out_vid else None
            if relocated is not None and relocated.stat().st_size > 0:
                self._set_file(group_id, path, output=str(relocated))
                files[path] = dict(entry, output=str(relocated))
                log.info("output for %s moved to %s", Path(path).name, relocated)
                continue
            missing.append(path)
        if missing:
            log.error("group %r: %d output(s) missing at cleanup time; keeping everything",
                      name, len(missing))
            self._mark_group(group_id, GROUP_RETAINED, note="outputs missing at cleanup")
            return

        if kind == "orphan" and not self.cfg.delete_orphans:
            log.info("group %r is complete; original kept (delete_orphans is off)", name)
            self._mark_group(group_id, GROUP_RETAINED, note="orphan retention")
            return

        # A file that was already at its destination is its own output.  It
        # must never reach the delete list, or cleanup would remove the
        # finished file and leave nothing behind.
        # Which files are still part of the torrent's payload, as their own
        # output?  That happens when finished files are written into the
        # download folder.  Removing a torrent takes its whole payload with
        # it, so one of these means the torrent must stay: deleting it would
        # take the finished file too.  A file MOVED into the library is a
        # different matter - it has left the payload, so it is neither at
        # risk nor waiting to be deleted.
        in_payload = {path for path, entry in files.items()
                      if self._same_file(entry.get("output") or "\0", path)}
        deletable = [path for path, entry in files.items()
                     if path not in in_payload and not entry.get("moved")]

        if kind == "torrent" and in_payload:
            log.warning("group %r holds its own output; originals kept", name)
            self._mark_group(group_id, GROUP_RETAINED, note="output among originals")
            return

        if not deletable:
            if kind == "torrent" and torrent_hash:
                # Nothing of ours is left in the payload, but the torrent
                # still has to go or qBittorrent keeps one whose files it can
                # no longer find - and its leftovers stay on disk.
                self._cleanup(group_id, kind, name, torrent_hash, [])
                return
            log.info("group %r needed no rewriting; nothing to clean up", name)
            self._mark_group(group_id, GROUP_CLEANED, note="already in place")
            return

        self._cleanup(group_id, kind, name, torrent_hash, deletable)

    def _torrent_exists(self, torrent_hash):
        """Whether qBittorrent still knows this torrent.

        Cleanup of a torrent group asks qBittorrent to remove the torrent
        along with its data.  If the torrent is already gone - removed by
        hand once the download finished, which is the normal thing to do -
        that call quietly does nothing, the group is marked cleaned, and the
        originals are never deleted.  They then sit in the download folder
        until discovery files them as orphans, which is a long way round to
        an outcome that should have happened here.
        """
        try:
            torrents = self.client.torrents()
        except QbtError as exc:
            # Unknown is not the same as gone: say it is still there, so the
            # API path is tried and a real failure is reported as one.
            log.warning("could not list torrents (%s); assuming %s still exists",
                        exc, torrent_hash[:12])
            return True
        return any((t.get("hash") or "").lower() == torrent_hash.lower()
                   for t in torrents)

    def _cleanup(self, group_id, kind, name, torrent_hash, paths):
        """Remove the originals.  The only destructive code in the project."""
        total = 0
        for path in paths:
            try:
                total += os.path.getsize(path)
            except OSError:
                pass

        if self.cfg.dry_run:
            log.warning("DRY RUN: would delete %d original(s) (%s) for %r",
                        len(paths), media.human_bytes(total), name)
            for path in paths:
                log.warning("DRY RUN:   would delete %s", path)
            if kind == "torrent" and torrent_hash:
                log.warning("DRY RUN:   would remove torrent %s with its files",
                            torrent_hash[:12])
            self._mark_group(group_id, GROUP_RETAINED, note="dry run")
            return

        if kind == "torrent" and torrent_hash and self._torrent_exists(torrent_hash):
            # deleteFiles=true removes the torrent AND its data in one call.
            try:
                self.client.delete(torrent_hash, delete_files=True)
            except QbtError as exc:
                log.error("could not remove torrent %s: %s; originals kept",
                          torrent_hash[:12], exc)
                self._mark_group(group_id, GROUP_RETAINED, note=f"delete failed: {exc}")
                return
            log.warning("removed torrent %r and reclaimed %s",
                        name, media.human_bytes(total))
            self._mark_group(group_id, GROUP_CLEANED, note="torrent removed with data")
            self._prune_index(paths)
            return

        removed = 0
        already = 0
        failed = 0
        for path in paths:
            try:
                os.unlink(path)
                removed += 1
            except FileNotFoundError:
                # Deleted by hand before we got to it.  The goal was for this
                # file not to be there, and it is not there, so this is the
                # job being already done - not an error worth alarming anyone
                # with.
                already += 1
            except OSError as exc:
                failed += 1
                log.error("could not delete %s: %s", path, exc)
        detail = ""
        if already:
            detail += f"; {already} already gone"
        if failed:
            detail += f"; {failed} could not be deleted"
        if paths:
            log.warning("deleted %d original(s), reclaimed %s for %r%s",
                        removed, media.human_bytes(total), name, detail)
        else:
            log.info("group %r is settled; no originals to delete", name)
        self._cleanup_empty_dirs(paths)
        self._mark_group(group_id, GROUP_CLEANED, note=f"{removed} file(s) deleted")
        self._prune_index(paths)

    def _cleanup_empty_dirs(self, paths):
        root = os.path.realpath(self.cfg.download_root)
        for path in paths:
            directory = os.path.dirname(os.path.realpath(path))
            while directory.startswith(root + os.sep):
                try:
                    if os.listdir(directory):
                        break
                    os.rmdir(directory)
                except OSError:
                    break
                directory = os.path.dirname(directory)

    def _prune_index(self, paths):
        wanted = {str(p) for p in paths}
        with self.lib.index.mutate() as data:
            for vid in [v for v, item in data["items"].items()
                        if item.get("path") in wanted]:
                data["items"].pop(vid, None)
        self.lib.index.flush(force=True)

    def _mark_group(self, group_id, state, note=""):
        with self.state.mutate() as data:
            group = data["groups"].get(group_id)
            if group:
                group["state"] = state
                group["note"] = note
                group["finished"] = time.time()
        self.state.flush(force=True)

    # -- audio delay ------------------------------------------------------------
    def _do_audio_variant(self, vid, track=None, delay_ms=None):
        """Build the variant that plays a chosen audio track, with a delay.

        Track choice and delay are one job on purpose.  Both need a file whose
        single audio track is the right one, both would claim the record's one
        variant slot, and doing them separately means the second request
        silently discards the first.  Either argument left as None keeps
        whatever the record already has.
        """
        record = self.lib.get(vid)
        if not record:
            return
        source = self.lib.safe_path(record.get("path"))
        if source is None or not source.is_file():
            log.warning("cannot set audio for %s: no readable source", vid)
            return

        if track is None:
            track = int(record.get("audio_track") or 0)
        if delay_ms is None:
            delay_ms = int(record.get("audio_delay_ms") or 0)
        track = max(0, int(track))
        delay_ms = int(delay_ms)

        previous = record.get("variant_path")
        # The file itself already plays track 0 at its native timing, so this
        # needs no variant at all.
        if track == 0 and delay_ms == 0:
            self.lib.put(vid, audio_delay_ms=0, audio_track=0,
                         play_path=None, variant_path=None)
            if previous:
                self._remove_variant(previous)
            log.info("audio reset to the original track for %s",
                     record.get("filename"))
            return

        try:
            info = media.probe(source, self.cfg.ffprobe)
        except MediaError as exc:
            log.error("cannot probe %s for audio: %s", source.name, exc)
            self.last_error = f"audio change failed: {exc}"
            return
        if not info.has_audio():
            log.warning("%s has no audio track", source.name)
            return
        if track >= len(info.audio):
            reason = (f"audio track {track + 1} does not exist: "
                      f"{source.name} has {len(info.audio)}")
            log.error(reason)
            self.last_error = reason
            return

        ok, available, required = media.have_space_for(info.size, self.cfg.variant_dir, self.cfg)
        if not ok:
            reason = (f"audio variant needs {media.human_bytes(required)}, "
                      f"only {media.human_bytes(available)} free")
            log.error(reason)
            self.last_error = reason
            return

        self.cfg.variant_dir.mkdir(parents=True, exist_ok=True)
        dest = self.cfg.variant_dir / f"{vid}.a{track}.{delay_ms:+d}ms.mp4"
        tmp = dest.with_name(f".{dest.name}.part")
        stage = f"audio track {track + 1}"
        if delay_ms:
            stage += f", delay {delay_ms:+d} ms"
        self.current = {"file": source.name, "stage": stage, "started": time.time()}
        try:
            command = media.build_audio_variant_command(
                source, tmp, info, self.cfg, track=track, delay_ms=delay_ms)
            media.run(command, timeout=6 * 3600, nice_level=self.cfg.nice)
            ok, reason = media.verify_output(
                info, tmp, self.cfg, tolerance=0.05,
                min_abs=max(3.0, abs(delay_ms) / 1000.0 + 2))
            if not ok:
                raise MediaError(reason)
        except MediaError as exc:
            tmp.unlink(missing_ok=True)
            log.error("audio variant failed for %s: %s", source.name, exc)
            self.last_error = f"audio change failed: {exc}"
            return
        finally:
            self.current = None

        os.replace(tmp, dest)
        self.lib.put(vid, audio_delay_ms=delay_ms, audio_track=track,
                     play_path=str(dest), variant_path=str(dest))
        log.info("audio variant ready for %s (%s)", source.name, stage)
        if previous and previous != str(dest):
            self._remove_variant(previous)
        self._prune_variants()

    # -- on-demand subtitles ----------------------------------------------
    def _do_subs(self, vid):
        """Collect subtitles for one title on request from the UI."""
        record = self.lib.get(vid)
        if not record:
            return
        source = self.lib.safe_path(record.get("path"))
        if source is None or not source.is_file():
            return
        try:
            info = media.probe(source, self.cfg.ffprobe)
        except MediaError as exc:
            log.warning("cannot probe %s for subtitles: %s", source.name, exc)
            return
        self.current = {"file": source.name, "stage": "subtitles", "started": time.time()}
        try:
            tracks, skipped = subs.collect(source, info, self.cfg.subtitle_dir,
                                           vid, self.cfg)
        except Exception as exc:          # noqa: BLE001
            log.warning("subtitle fetch failed for %s: %s", source.name, exc)
            return
        finally:
            self.current = None
        self.lib.put(vid, subtitles=tracks, subtitles_skipped=skipped)
        log.info("subtitles for %s: %d track(s)", source.name, len(tracks))

    def _remove_variant(self, path):
        safe = self.lib.safe_path(path)
        if safe is None:
            return
        try:
            safe.relative_to(Path(os.path.realpath(self.cfg.variant_dir)))
        except ValueError:
            return                      # refuse to delete outside the variant dir
        try:
            safe.unlink()
            log.info("removed old audio variant %s", safe.name)
        except OSError:
            pass

    def _prune_variants(self):
        """Keep variants under the configured count and age."""
        directory = self.cfg.variant_dir
        if not directory.is_dir():
            return
        try:
            entries = [e for e in directory.iterdir()
                       if e.is_file() and e.suffix == ".mp4"]
        except OSError:
            return
        in_use = {
            item.get("variant_path")
            for item in self.lib.all_items().values()
            if item.get("variant_path")
        }
        now = time.time()
        ttl = self.cfg.variant_ttl_days * 86400
        entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
        keep = 0
        for entry in entries:
            path = str(entry)
            expired = (now - entry.stat().st_mtime) > ttl
            if path in in_use and not expired and keep < self.cfg.max_variants:
                keep += 1
                continue
            if path in in_use:
                for vid, item in self.lib.all_items().items():
                    if item.get("variant_path") == path:
                        self.lib.put(vid, audio_delay_ms=0, audio_track=0,
                                     play_path=None, variant_path=None)
            try:
                entry.unlink()
                log.info("pruned audio variant %s", entry.name)
            except OSError:
                pass

    # -- library refresh -----------------------------------------------------
    def _rescan_library(self):
        count = self.lib.scan(resolve_online=bool(self.resolver))
        self.scan_generation += 1
        log.info("library scan found %d file(s)", count)
        if self.resolver is not None:
            self.resolver.flush()
