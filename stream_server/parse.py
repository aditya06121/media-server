"""Filename and folder parsing.

The strategy is left-to-right truncation rather than one large regex: in
practically every release name the title comes first, so the job is to find
where the *release metadata* starts and cut there.

Nothing in this module touches the filesystem or the network, which is what
makes it cheap to unit test.  Enrichment from ffprobe tags, .nfo files and the
online resolvers happens in library.py on top of what comes out of here.
"""

import re
from dataclasses import dataclass, field

VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".m2ts", ".mts",
    ".wmv", ".flv", ".webm", ".mpg", ".mpeg", ".divx", ".ogm", ".rmvb",
}

SUBTITLE_EXTS = {".srt", ".vtt", ".ass", ".ssa", ".sub"}

# Paths containing any of these are never part of the library.
JUNK_PATH_WORDS = {
    "sample", "samples", "extras", "featurette", "featurettes", "trailer",
    "trailers", "behind the scenes", "deleted scenes", "bonus", "proof",
    "screens", "subs", "subtitles",
}

# A title that reduces to one of these carries no information.
GENERIC_TITLES = {
    "video", "movie", "film", "episode", "ep", "new", "download", "output",
    "untitled", "sample", "title", "clip", "temp", "tmp", "test", "final",
    "unknown", "media", "vid", "track", "main", "full", "part", "out",
}

# ---------------------------------------------------------------------------
# Release metadata markers.  The earliest match that still leaves a non-empty
# title becomes the cut point.
# ---------------------------------------------------------------------------
# Bumped whenever these rules change. A file already in the index is not
# re-parsed while its size and mtime are the same, so without a stamp a fix
# here would only ever reach files downloaded after it - and the library the
# fix was written for would keep the old, wrong title forever.
PARSE_GENERATION = 2

_MARKER_GROUPS = [
    # resolution
    r"(?:240|360|480|540|576|720|1080|1440|2160|4320)[pi]",
    r"4k|8k|uhd|fhd|hdr10\+?|hdr|dolby[\s._-]?vision|dovi|sdr|imax|hybrid",
    # source
    r"web[\s._-]?dl|web[\s._-]?rip|webrip|web|blu[\s._-]?ray|bluray|bdrip"
    r"|bdremux|bd[\s._-]?rip|brrip|remux|hdtv|pdtv|dvdrip|dvdscr|dvd[\s._-]?r"
    r"|hdrip|camrip|telesync|hdcam|vodrip|screener",
    # video codec
    r"x\.?26[45]|h\.?26[45]|hevc|avc|av1|xvid|divx|vp9|mpeg-?2",
    r"10[\s._-]?bit|8[\s._-]?bit|hi10p?",
    # audio
    r"ddp?\+?5[\s._-]?1|ddp?\+?7[\s._-]?1|ddp|dd\+|eac3|ac3"
    r"|dts[\s._-]?hd(?:[\s._-]?ma)?|dts[\s._-]?x|dts|truehd|atmos"
    r"|aac(?:[\s._-]?2[\s._-]?0)?|flac|opus|mp3"
    r"|2[\s._-]?0ch|5[\s._-]?1ch|7[\s._-]?1ch",
    # language of the dub or the subs: only ever stripped when the language
    # is followed by dub/sub/audio, so "The English Patient" keeps its name
    # while "Your.Name.2016.English.Dub" does not become "Your Name English
    # Dub".
    r"(?:english|japanese|hindi|tamil|telugu|korean|chinese|mandarin"
    r"|cantonese|spanish|french|german|italian|portuguese|russian|arabic"
    r"|thai|turkish|polish|dutch|swedish|danish|norwegian|finnish"
    r"|indonesian|vietnamese|malay|bengali|marathi|punjabi|kannada"
    r"|malayalam|urdu|latino|castellano)"
    r"[\s._-]?(?:dub(?:bed)?|sub(?:bed|s)?|audio)",
    # edition / flags
    r"repack|proper|internal|limited|unrated|uncut|extended|remastered"
    r"|theatrical|directors?[\s._-]?cut|final[\s._-]?cut|dub(?:bed)?|subbed"
    r"|multi|dual[\s._-]?audio|retail|readnfo|hc|korsub",
    # streaming services
    r"amzn|nflx|dsnp|atvp|hulu|pcok|hmax|stan|crav|itunes|crunchyroll|cr",
    # pack markers
    r"complete|batch|season[\s._-]?pack",
]

_MARKER_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s._\-\[\]()]))(?:" + "|".join(_MARKER_GROUPS) + r")(?=$|[\s._\-\[\]()])",
    re.IGNORECASE,
)

# A parenthesised year is itself a reliable cut point: "Blade Runner 2049 (2017)".
_PAREN_YEAR_RE = re.compile(r"[\[(]\s*((?:19|20)\d{2})\s*[\])]")
_YEAR_TOKEN_RE = re.compile(r"(?:(?<=^)|(?<=[\s._\-\[\]()]))((?:19|20)\d{2})(?=$|[\s._\-\[\]()])")

# ---------------------------------------------------------------------------
# Episode patterns, most specific first.
# ---------------------------------------------------------------------------
_BOUND_L = r"(?:(?<=^)|(?<=[\s._\-\[\]()]))"
_BOUND_R = r"(?=$|[\s._\-\[\]()])"

_EP_PATTERNS = [
    # S01E02, S01E02E03, S01E02-E03, s01.e02
    (re.compile(
        _BOUND_L + r"s(\d{1,3})[\s._-]{0,2}e(\d{1,4})"
        r"(?:[\s._-]{0,2}(?:e|-)[\s._-]{0,2}(\d{1,4}))?" + _BOUND_R, re.I), "se"),
    # 1x02
    (re.compile(_BOUND_L + r"(\d{1,2})x(\d{1,3})" + _BOUND_R, re.I), "se"),
    # Season 1 Episode 2
    (re.compile(r"season[\s._-]{0,2}(\d{1,3})[\s._-]{0,3}(?:episode|ep|e)[\s._-]{0,2}(\d{1,4})", re.I), "se"),
]

# Episode number with no season: "E02", "Episode 2".  Season comes from the
# folder.  Lower confidence than the patterns above.
_EP_ONLY_RE = re.compile(_BOUND_L + r"e(?:p|pisode)?[\s._-]{0,2}(\d{1,4})" + _BOUND_R, re.I)

# Anime style absolute numbering: "Frieren - 12 (1080p)".
_ABS_EP_RE = re.compile(r"[\s._]-[\s._](\d{1,4})" + _BOUND_R)

# Season-only, for folder names: "S03", "Season 3", "Staffel 3".
_SEASON_DIR_RE = re.compile(
    r"^(?:season|series|saison|staffel|temporada|s)[\s._-]*(\d{1,3})$", re.I)

# A trailing season token on a pack name: "The.Bear.S03", "Dark Season 2".
# Requires an s/season word so titles that merely end in a number ("Taxi 3")
# are left alone.
_TRAILING_SEASON_RE = re.compile(
    r"[\s._-]+(?:s|season|series|saison|staffel|temporada)[\s._-]?(\d{1,3})\s*$", re.I)

# Terminator of a dotted acronym, e.g. the final dot of "S.W.A.T."
_ACRONYM_TAIL_RE = re.compile(r"(?:\b[A-Za-z]\.){2,}$")

# Leading noise.
_SITE_PREFIX_RE = re.compile(r"^\s*(?:www[\s._]*\.)?[\w-]+\.(?:com|net|org|info|me|to|tv|cc|io)\s*[-_]\s*", re.I)
_GROUP_PREFIX_RE = re.compile(r"^\s*[\[(][^\])]{1,40}[\])]\s*")
_INDEX_PREFIX_RE = re.compile(r"^\s*\d{1,3}\s*[.)\-]\s+")

_HEX_RE = re.compile(r"^[0-9a-f]{8,}$", re.I)
_SHORT_CODE_RE = re.compile(r"^[a-z]{0,4}[\s._-]*\d{1,6}([\s._-]*\d{1,3})*$", re.I)


@dataclass
class Parsed:
    kind: str = "unknown"          # series | movie | unknown
    title: str = ""
    year: int = None
    season: int = None
    episode: int = None
    episode_end: int = None        # for S01E02E03 style multi-episode files
    episode_title: str = ""
    confidence: float = 0.0
    alts: list = field(default_factory=list)   # alternative title guesses
    reasons: list = field(default_factory=list)

    @property
    def key(self):
        """Stable grouping key: punctuation-free, lowercase title."""
        return normalize_key(self.title)

    @property
    def confident(self):
        return self.confidence >= 0.5


def normalize_key(title):
    text = re.sub(r"[^0-9a-z]+", " ", (title or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def desep(text):
    """Turn dots and underscores into spaces, preserving dotted acronyms.

    ``The.Bear`` -> ``The Bear`` but ``S.W.A.T.`` stays ``S.W.A.T.`` because a
    run of two or more single letters is an acronym, not separated words.
    """
    parts = re.split(r"[._]+", text)
    out = []
    i = 0
    while i < len(parts):
        j = i
        while j < len(parts) and len(parts[j]) == 1 and parts[j].isalpha():
            j += 1
        if j - i >= 2:
            out.append(".".join(parts[i:j]) + ".")
            i = j
        else:
            if parts[i]:
                out.append(parts[i])
            i += 1
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def _clean_title(text):
    text = _SITE_PREFIX_RE.sub("", text)
    # Strip a leading [Group] only if something survives it.
    stripped = _GROUP_PREFIX_RE.sub("", text)
    if stripped.strip(" .-_"):
        text = stripped
    text = _INDEX_PREFIX_RE.sub("", text)
    text = desep(text)
    text = re.sub(r"[\[\](){}]", " ", text)
    text = re.sub(r"\s*[-–—]\s*$", "", text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"^[\s._\-]+", "", text)
    text = re.sub(r"[\s\-_]+$", "", text)
    # Only strip trailing dots that are separators, not the final dot of an
    # acronym like "S.W.A.T."
    if not _ACRONYM_TAIL_RE.search(text):
        text = re.sub(r"\.+$", "", text)
    return text


def _cut_points(name):
    """Indices where release metadata appears to begin, earliest first."""
    points = set()
    for match in _MARKER_RE.finditer(name):
        points.add(match.start())
    for match in _PAREN_YEAR_RE.finditer(name):
        points.add(match.start())
    return sorted(points)


def _find_episode(name):
    """Return (season, episode, episode_end, start_index, kind) or None."""
    best = None
    for pattern, _kind in _EP_PATTERNS:
        for match in pattern.finditer(name):
            season = int(match.group(1))
            episode = int(match.group(2))
            end = None
            if match.lastindex and match.lastindex >= 3 and match.group(3):
                candidate = int(match.group(3))
                if candidate > episode:
                    end = candidate
            # Prefer the earliest match in the string: later ones are usually
            # part of a release group name or a duplicated tag.
            if best is None or match.start() < best[3]:
                best = (season, episode, end, match.start(), "se")
    return best


def _is_hashlike(title):
    compact = re.sub(r"[\s._-]+", "", title)
    if not compact:
        return False
    if _HEX_RE.match(compact) and not compact.isdigit():
        return True
    if len(compact) <= 9 and _SHORT_CODE_RE.match(title.strip()):
        return True
    return False


def _is_generic(title):
    tokens = normalize_key(title).split()
    if not tokens:
        return True
    if len(tokens) <= 2 and any(t in GENERIC_TITLES for t in tokens):
        return True
    return False


def _extract_year(title_text, prefer=None):
    """Pull a year out of the title remainder.

    The last year-shaped token wins, so ``Blade Runner 2049 2017`` keeps 2049
    in the title and reports 2017 as the year.
    """
    if prefer:
        return prefer, title_text
    matches = list(_YEAR_TOKEN_RE.finditer(title_text))
    if not matches:
        return None, title_text
    match = matches[-1]
    year = int(match.group(1))
    remainder = (title_text[: match.start()] + " " + title_text[match.end():])
    return year, re.sub(r"\s+", " ", remainder).strip(" .-_")


def parse_name(name, is_dir=False):
    """Parse a single filename stem or directory name."""
    original = (name or "").strip()
    result = Parsed()
    if not original:
        result.reasons.append("empty name")
        return result

    paren_year_match = _PAREN_YEAR_RE.search(original)
    paren_year = int(paren_year_match.group(1)) if paren_year_match else None

    episode_info = _find_episode(original)
    cut_candidates = _cut_points(original)
    if episode_info:
        cut_candidates.append(episode_info[3])
    cut_candidates = sorted(set(cut_candidates))

    # Pick the earliest cut that still leaves a usable title.  This saves names
    # like "The.Web.1947" where a source keyword appears inside the real title.
    title_text = ""
    used_cut = None
    for cut in cut_candidates:
        candidate = _clean_title(original[:cut])
        if candidate:
            title_text = candidate
            used_cut = cut
            break
    if used_cut is None:
        title_text = _clean_title(original)

    season = episode = episode_end = None
    episode_title = ""
    kind = "unknown"

    if episode_info:
        season, episode, episode_end, ep_start, _ = episode_info
        kind = "series"
        result.reasons.append("season/episode pattern")
        # Text between the S/E marker and the first release marker is the
        # episode title.
        after = original[ep_start:]
        ep_match = None
        for pattern, _k in _EP_PATTERNS:
            ep_match = pattern.match(after)
            if ep_match:
                break
        if ep_match:
            tail = after[ep_match.end():]
            tail_cuts = _cut_points(tail)
            tail = tail[: tail_cuts[0]] if tail_cuts else tail
            episode_title = _clean_title(tail)
    else:
        abs_match = _ABS_EP_RE.search(original[: used_cut if used_cut else len(original)])
        if abs_match and not is_dir:
            episode = int(abs_match.group(1))
            season = 1
            kind = "series"
            result.reasons.append("absolute episode number")
            title_text = _clean_title(original[: abs_match.start()]) or title_text

    # A trailing "S03" on a pack name is a season marker, not part of the title.
    season_suffix = _TRAILING_SEASON_RE.search(title_text)
    if season_suffix:
        if season is None:
            season = int(season_suffix.group(1))
            result.reasons.append("season from trailing pack marker")
        title_text = _clean_title(title_text[: season_suffix.start()])

    # A parenthesised year is authoritative, so leave the title alone: that is
    # what keeps "Blade Runner 2049 (2017)" from losing its 2049.
    year, title_text = _extract_year(title_text, prefer=paren_year)

    # For a series, "Space 1999" must not lose its year-shaped title word, so
    # keep both spellings and let the online resolver choose.
    alts = []
    if year and kind == "series":
        with_year = f"{title_text} {year}".strip()
        alts.append(with_year)
    if kind == "unknown" and year:
        kind = "movie"
        result.reasons.append("year with no episode pattern")

    result.kind = kind
    result.title = title_text
    result.year = year
    result.season = season
    result.episode = episode
    result.episode_end = episode_end
    result.episode_title = episode_title
    result.alts = alts

    # -- confidence -------------------------------------------------------
    score = 0.35
    if episode is not None and season is not None and episode_info:
        score += 0.35
    elif episode is not None:
        score += 0.15
    if year:
        score += 0.2
    tokens = normalize_key(title_text).split()
    if len(tokens) >= 2:
        score += 0.1
    if len(normalize_key(title_text)) >= 6:
        score += 0.1
    if not title_text:
        score -= 0.5
        result.reasons.append("no title text")
    if _is_hashlike(title_text):
        score -= 0.5
        result.reasons.append("title looks like a hash or disc label")
    if _is_generic(title_text):
        score -= 0.45
        result.reasons.append("title is a generic word")
    result.confidence = max(0.0, min(1.0, round(score, 3)))
    return result


def season_from_dirname(name):
    """Return a season number if the directory name denotes one."""
    cleaned = desep((name or "").strip())
    match = _SEASON_DIR_RE.match(cleaned)
    if match:
        return int(match.group(1))
    match = _SEASON_DIR_RE.match((name or "").strip())
    if match:
        return int(match.group(1))
    return None


def is_junk_path(parts):
    """True if any path component marks the file as an extra or a sample."""
    for part in parts:
        token = normalize_key(part)
        if token in JUNK_PATH_WORDS:
            return True
        for word in ("sample", "featurette", "trailer"):
            if re.search(rf"(?:^|[\s._-]){word}s?(?:$|[\s._-])", part, re.I):
                return True
    return False


def parse_media_path(rel_parts):
    """Parse a path relative to a media root, using folders for context.

    ``rel_parts`` is the tuple of path components, the last being the filename
    including its extension.
    """
    rel_parts = tuple(rel_parts)
    if not rel_parts:
        return Parsed()

    filename = rel_parts[-1]
    stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", filename)
    dirs = list(rel_parts[:-1])

    file_parsed = parse_name(stem)

    # Walk up looking for a season directory, then take the directory above it
    # as the show directory.
    season_dir_index = None
    season_from_dir = None
    for index in range(len(dirs) - 1, -1, -1):
        found = season_from_dirname(dirs[index])
        if found is not None:
            season_dir_index = index
            season_from_dir = found
            break

    if season_dir_index is not None and season_dir_index > 0:
        show_dir = dirs[season_dir_index - 1]
    elif season_dir_index is not None:
        show_dir = None
    else:
        show_dir = dirs[-1] if dirs else None

    dir_parsed = parse_name(show_dir, is_dir=True) if show_dir else Parsed()

    merged = Parsed()
    merged.reasons = list(file_parsed.reasons)

    # Episode numbering: filename wins, folder supplies the season.
    merged.episode = file_parsed.episode
    merged.episode_end = file_parsed.episode_end
    merged.episode_title = file_parsed.episode_title
    merged.season = file_parsed.season

    if merged.episode is None:
        # "E02.mkv" or "02.mkv" inside a season folder.
        only = _EP_ONLY_RE.search(stem)
        if only:
            merged.episode = int(only.group(1))
            merged.reasons.append("episode number without season")
        elif season_from_dir is not None and re.fullmatch(r"\s*\d{1,3}\s*", stem):
            merged.episode = int(stem.strip())
            merged.reasons.append("bare episode number in season folder")

    if merged.season is None and season_from_dir is not None:
        merged.season = season_from_dir
        merged.reasons.append("season from folder")
    if merged.season is None and dir_parsed.season is not None:
        merged.season = dir_parsed.season
        merged.reasons.append("season from folder pack marker")
    if merged.season is None and merged.episode is not None:
        merged.season = 1
        merged.reasons.append("assumed season 1")

    # Title: trust the filename when it is confident, else fall back to the
    # folder, which survives renaming far better.
    candidates = []
    if file_parsed.title and file_parsed.confident:
        candidates.append(("file", file_parsed))
        if dir_parsed.title:
            candidates.append(("dir", dir_parsed))
    else:
        if dir_parsed.title and dir_parsed.confidence >= file_parsed.confidence:
            candidates.append(("dir", dir_parsed))
            if file_parsed.title:
                candidates.append(("file", file_parsed))
        else:
            candidates.append(("file", file_parsed))
            if dir_parsed.title:
                candidates.append(("dir", dir_parsed))

    source, chosen = candidates[0]
    merged.title = chosen.title
    merged.year = chosen.year or file_parsed.year or dir_parsed.year
    if source == "dir":
        merged.reasons.append("title from folder name")

    alts = []
    for _src, parsed in candidates[1:]:
        if parsed.title and normalize_key(parsed.title) != normalize_key(merged.title):
            alts.append(parsed.title)
    for alt in file_parsed.alts + dir_parsed.alts:
        if normalize_key(alt) != normalize_key(merged.title):
            alts.append(alt)
    merged.alts = list(dict.fromkeys(alts))

    if merged.episode is not None:
        merged.kind = "series"
    elif merged.year or dir_parsed.kind == "movie" or file_parsed.kind == "movie":
        merged.kind = "movie"
    else:
        merged.kind = "unknown"

    # Recompute confidence from the merged result.
    score = 0.35
    if merged.episode is not None and file_parsed.episode is not None:
        score += 0.35
    elif merged.episode is not None:
        score += 0.2
    if merged.year:
        score += 0.2
    tokens = normalize_key(merged.title).split()
    if len(tokens) >= 2:
        score += 0.1
    if len(normalize_key(merged.title)) >= 6:
        score += 0.1
    if not merged.title:
        score -= 0.6
    if _is_hashlike(merged.title):
        score -= 0.5
    if _is_generic(merged.title):
        score -= 0.45
    merged.confidence = max(0.0, min(1.0, round(score, 3)))
    if merged.kind == "unknown" or not merged.title:
        merged.kind = merged.kind if merged.title else "unknown"
    return merged
