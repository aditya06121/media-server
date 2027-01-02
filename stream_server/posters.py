"""Poster art and, just as importantly, online title resolution.

TVMaze (no key) handles series; TMDB (optional key) handles movies.  The same
lookup that fetches a poster also returns the *canonical* title, which is how a
mangled filename such as ``the.ofc.us.s01e01`` ends up displayed as
"The Office (US)".

Everything is cached on disk.  Failures are cached too, with a cooldown, so an
unresolvable title does not re-query the API on every scan.
"""

import difflib
import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .parse import normalize_key
from .store import JsonStore

log = logging.getLogger("posters")

TVMAZE_SEARCH = "https://api.tvmaze.com/search/shows?q={query}"
TMDB_SEARCH = "https://api.themoviedb.org/3/search/movie"
TMDB_FIND = "https://api.themoviedb.org/3/find/{imdb_id}"
TMDB_IMAGE = "https://image.tmdb.org/t/p/w342{path}"

# A generic client name on purpose: no user or host details go to third parties.
USER_AGENT = "stream-server/1.0 (+local media server)"

NEGATIVE_COOLDOWN = 7 * 24 * 3600     # retry an unresolved title once a week
REQUEST_SPACING = 0.5                 # seconds between outbound API calls
MAX_POSTER_BYTES = 3 * 1024 * 1024


class Resolver:
    def __init__(self, cfg):
        self.cfg = cfg
        self.cache = JsonStore(cfg.state_dir / "metadata.json",
                               default={"series": {}, "movie": {}}, min_interval=5.0)
        self._net_lock = threading.Lock()
        self._last_request = 0.0
        self.enabled = cfg.posters

    # -- HTTP -------------------------------------------------------------
    def _get(self, url, timeout=10, binary=False):
        with self._net_lock:
            wait = REQUEST_SPACING - (time.monotonic() - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
        request = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "*/*" if binary else "application/json",
        })
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if binary:
                return response.read(MAX_POSTER_BYTES + 1)
            return json.loads(response.read(2 * 1024 * 1024).decode("utf-8", "replace"))

    # -- cache ------------------------------------------------------------
    def _cached(self, kind, key):
        with self.cache.mutate() as data:
            entry = data.setdefault(kind, {}).get(key)
        if not entry:
            return None
        if entry.get("status") == "miss":
            if time.time() - entry.get("checked", 0) > NEGATIVE_COOLDOWN:
                return None
        return entry

    def _store(self, kind, key, entry):
        entry["checked"] = time.time()
        with self.cache.mutate() as data:
            data.setdefault(kind, {})[key] = entry
        return entry

    # -- resolution --------------------------------------------------------
    def resolve(self, kind, title, year=None, alts=(), imdb_id=None):
        """Return a cache entry: canonical title, poster file and source id.

        Never raises; on any failure it records a miss and returns it so the
        caller just shows a placeholder.
        """
        if not title and not imdb_id:
            return None
        key = normalize_key(title) or (imdb_id or "")
        if year and kind == "movie":
            key = f"{key} {year}"
        if not key:
            return None

        cached = self._cached(kind, key)
        if cached is not None:
            return cached
        if not self.enabled:
            return None
        if kind == "movie" and not self.cfg.tmdb_api_key:
            # Nothing was asked, so nothing was answered. Recording this as a
            # miss would look identical to "searched and found nothing" and
            # hold the title back for the whole cooldown after a key arrives,
            # which is exactly when somebody is waiting to see it work.
            return None

        candidates = [title] + [a for a in alts if a]
        try:
            if kind == "series":
                found = self._resolve_series(candidates, year)
            else:
                found = self._resolve_movie(candidates, year, imdb_id)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
                OSError, ValueError) as exc:
            log.info("lookup failed for %r: %s", title, exc)
            # A network error is not a permanent miss: use a short cooldown by
            # recording it with an older timestamp.
            entry = {"status": "miss", "reason": "network"}
            entry["checked"] = time.time() - NEGATIVE_COOLDOWN + 3600
            with self.cache.mutate() as data:
                data.setdefault(kind, {})[key] = entry
            return entry

        if not found:
            return self._store(kind, key, {"status": "miss", "reason": "no match"})

        poster_file = None
        if found.get("poster_url"):
            poster_file = self._download_poster(found["poster_url"])
        return self._store(kind, key, {
            "status": "ok",
            "title": found.get("title") or title,
            "year": found.get("year") or year,
            "source": found.get("source"),
            "source_id": found.get("source_id"),
            "poster": poster_file,
            "overview": (found.get("overview") or "")[:600],
        })

    def _best_match(self, query, options):
        """Pick the closest option by normalised string similarity."""
        target = normalize_key(query)
        best, best_ratio = None, 0.0
        for option in options:
            name = normalize_key(option.get("title") or "")
            if not name:
                continue
            ratio = difflib.SequenceMatcher(None, target, name).ratio()
            # An exact prefix match ("the office" vs "the office us") is strong.
            if name.startswith(target) or target.startswith(name):
                ratio = max(ratio, 0.85)
            if ratio > best_ratio:
                best, best_ratio = option, ratio
        if best is not None and best_ratio >= 0.6:
            return best
        return None

    def _resolve_series(self, candidates, year):
        for candidate in candidates:
            if not candidate:
                continue
            url = TVMAZE_SEARCH.format(query=urllib.parse.quote(candidate))
            results = self._get(url) or []
            options = []
            for result in results:
                show = result.get("show") or {}
                image = show.get("image") or {}
                premiered = (show.get("premiered") or "")[:4]
                options.append({
                    "title": show.get("name") or "",
                    "year": int(premiered) if premiered.isdigit() else None,
                    "poster_url": image.get("medium") or image.get("original"),
                    "source": "tvmaze",
                    "source_id": show.get("id"),
                    "overview": re.sub(r"<[^>]+>", "", show.get("summary") or ""),
                    "_score": result.get("score", 0),
                })
            match = self._best_match(candidate, options)
            if match:
                return match
        return None

    def _resolve_movie(self, candidates, year, imdb_id):
        if not self.cfg.tmdb_api_key:
            return None
        key = self.cfg.tmdb_api_key

        if imdb_id:
            url = TMDB_FIND.format(imdb_id=urllib.parse.quote(imdb_id))
            query = urllib.parse.urlencode({"api_key": key, "external_source": "imdb_id"})
            data = self._get(f"{url}?{query}") or {}
            for movie in data.get("movie_results") or []:
                return self._tmdb_entry(movie)

        for candidate in candidates:
            if not candidate:
                continue
            params = {"api_key": key, "query": candidate, "include_adult": "false"}
            if year:
                params["year"] = str(year)
            data = self._get(f"{TMDB_SEARCH}?{urllib.parse.urlencode(params)}") or {}
            options = [self._tmdb_entry(m) for m in (data.get("results") or [])]
            match = self._best_match(candidate, options)
            if match:
                return match
            # Retry without the year: release years often disagree by one.
            if year:
                params.pop("year")
                data = self._get(f"{TMDB_SEARCH}?{urllib.parse.urlencode(params)}") or {}
                options = [self._tmdb_entry(m) for m in (data.get("results") or [])]
                match = self._best_match(candidate, options)
                if match:
                    return match
        return None

    @staticmethod
    def _tmdb_entry(movie):
        released = (movie.get("release_date") or "")[:4]
        path = movie.get("poster_path")
        return {
            "title": movie.get("title") or movie.get("original_title") or "",
            "year": int(released) if released.isdigit() else None,
            "poster_url": TMDB_IMAGE.format(path=path) if path else None,
            "source": "tmdb",
            "source_id": movie.get("id"),
            "overview": movie.get("overview") or "",
        }

    # -- poster files -------------------------------------------------------
    def _download_poster(self, url):
        name = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + ".jpg"
        dest = self.cfg.poster_dir / name
        if dest.exists() and dest.stat().st_size > 0:
            return name
        try:
            payload = self._get(url, timeout=20, binary=True)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            log.info("poster download failed: %s", exc)
            return None
        if not payload or len(payload) > MAX_POSTER_BYTES:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        try:
            tmp.write_bytes(payload)
            tmp.replace(dest)
        except OSError as exc:
            log.info("poster could not be cached: %s", exc)
            return None
        return name

    def poster_path(self, name):
        """Resolve a cached poster filename to a path, rejecting traversal."""
        if not name or "/" in name or "\\" in name or name.startswith("."):
            return None
        candidate = (self.cfg.poster_dir / name).resolve()
        try:
            candidate.relative_to(self.cfg.poster_dir.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def flush(self):
        self.cache.flush(force=True)


def placeholder_svg(label, kind="movie"):
    """An inline placeholder so a failed lookup still renders something."""
    initials = "".join(word[0] for word in re.split(r"\s+", label.strip())[:3] if word)
    initials = (initials or "?").upper()[:3]
    safe = (initials.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    hue = int(hashlib.sha1(label.encode("utf-8")).hexdigest()[:4], 16) % 360
    icon = "\u25b6" if kind != "series" else "\u25a6"
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 342 513" '
        'width="342" height="513" role="img">'
        f'<rect width="342" height="513" fill="hsl({hue},26%,22%)"/>'
        f'<text x="171" y="250" font-family="system-ui,sans-serif" font-size="96" '
        f'font-weight="700" fill="hsl({hue},34%,62%)" text-anchor="middle">{safe}</text>'
        f'<text x="171" y="330" font-size="44" fill="hsl({hue},30%,46%)" '
        f'text-anchor="middle">{icon}</text>'
        "</svg>"
    ).encode("utf-8")
