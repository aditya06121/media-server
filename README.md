# stream-server

A small, self-hosted media server for your own video files. Python standard
library only: no database, no Docker, no Node, no build step. It watches
qBittorrent for finished downloads, files them into a library without ever
re-encoding the video, and serves them to a browser — including the Silk
browser on a Fire TV Stick, driven entirely by the remote.

Built for a Raspberry Pi Zero 2 W: idle memory is around 27 MB, one processing
job runs at a time at the lowest CPU and IO priority, and video is sent with
`sendfile` so streaming costs almost no CPU.

---

## Contents

- [What it does](#what-it-does)
- [Requirements](#requirements)
- [Install on the Pi](#install-on-the-pi)
- [Deploying changes from the Mac](#deploying-changes-from-the-mac)
- [Configuration](#configuration)
- [Where your files end up](#where-your-files-end-up)
- [How titles are worked out](#how-titles-are-worked-out)
- [The processing pipeline](#the-processing-pipeline)
- [Using it on a Fire TV](#using-it-on-a-fire-tv)
- [Logs and day-to-day commands](#logs-and-day-to-day-commands)
- [Uninstall](#uninstall)
- [Tests](#tests)
- [What could not be tested without the Pi](#what-could-not-be-tested-without-the-pi)
- [Known limits](#known-limits)

---

## What it does

- **Library** — a poster grid of series (with seasons and episodes) and movies,
  built from filenames and folders, plus an *Unsorted* row for anything it
  could not name.
- **Posters** — TVMaze for series, TMDB for movies (optional API key), cached
  on disk, with a generated placeholder when a lookup fails.
- **Player** — play, pause, seek by HTTP Range, fullscreen, playback speed
  0.5×–2×.
- **Continue watching** — position saved every five seconds, resumes where you
  left off, marked finished at 90%.
- **Subtitles** — embedded text tracks and `.srt` files beside the video are
  extracted to WebVTT *on demand, in the request itself*, off the processing
  queue, so opening the subtitle menu never waits behind a remux. The player
  also warms the cache the moment it opens. In the menu you can pick the
  **language** and the **source site**, and results stack up so you can try
  several and choose between the files. Only the download itself, being
  network-bound, finishes in the background with the menu refreshing itself.
- **Audio tracks** — every audio track in the source is kept, and the Audio
  menu lists them by language, channel layout and name ("Hindi 5.1 — Dubbed").
  Picking one builds a copy that plays it, which is usually a stream copy and
  so takes seconds rather than minutes.
- **Audio delay** — ±2 s per title, built by copying the video stream and
  shifting only the audio. Your place in the episode is kept. Delay and track
  choice share one file, so they can be used together.
- **Delete from the UI** — an episode, a season, or a whole series. Takes the
  video file, its variant, its subtitles and your saved position, and takes
  the original along with the library copy so the episode does not simply get
  converted again. Behind a confirmation dialog that focuses Cancel first and
  traps the remote inside itself, because it cannot be undone.
- **Status per title** — processing, ready, may not play, failed.
- **Processing** — polls qBittorrent every 30 s and files each download into
  the library. Most files are simply moved: the video stream is never
  re-encoded and browsers demux Matroska happily, so the container on its own
  is no reason to rewrite 2 GB. A file is rewritten only when its audio will
  not decode in a browser (AC3, E-AC3, DTS, TrueHD), and then the video is
  still copied. A rewrite is verified with ffprobe before the torrent and its
  data are removed.

---

## Requirements

- Raspberry Pi OS (Debian trixie) or anything else with Python 3.9+ and ffmpeg
- `ffmpeg` and `ffprobe`
- `qbittorrent-nox` with its Web API reachable (optional — set
  `enabled = false` to run as a plain library server)
- `subliminal` (optional, see below)

---

## Install on the Pi

Debian ships qBittorrent as a *templated* unit, so check it with the instance
name — `systemctl is-active qbittorrent-nox` without it will say `inactive`
even when it is running:

```bash
systemctl is-active qbittorrent-nox@$USER.service
sudo ss -tlnp | grep ':8080'
```

```bash
ssh aditya@192.168.1.12
git clone https://github.com/YOUR-USER/stream-server.git ~/stream-server
cd ~/stream-server
chmod +x install.sh uninstall.sh
./install.sh
```

`install.sh` installs the apt packages, creates `~/media/series`,
`~/media/library` and the state directories, copies `config.example.ini` to
`config.ini`, checks that the server starts, then installs and starts the
systemd unit. It is safe to re-run.

Then put your qBittorrent Web UI password where the server can read it:

```bash
printf '%s' 'your-password' > ~/.qbt-pass
chmod 600 ~/.qbt-pass
sudo systemctl restart stream-server
```

The password is read from that file at the moment it is needed. It is never
copied into `config.ini`, never put in a URL, and a logging filter redacts it
from any log line as a second line of defence.

Open `http://192.168.1.12:8000`.

### A note on subliminal

The Debian `subliminal` package was removed from testing in March 2025 over a
`python-aiounittest` dependency problem, so `apt install subliminal` may simply
fail on trixie. `install.sh` tries apt, falls back to a private venv under
`~/.local/share/stream-server/venv`, and if both fail the feature disables
itself. Embedded subtitle tracks and `.srt` files beside a video keep working
either way — only *automatic download* is lost.

---

## Deploying changes from the Mac

You asked to push to GitHub and pull on the Pi, which is the cleanest route:

```bash
# on the Mac
git add -A && git commit -m "..." && git push

# on the Pi
cd ~/stream-server && git pull && sudo systemctl restart stream-server
```

`config.ini` is gitignored, so a pull never overwrites your settings. If the
systemd unit itself changed, re-run `./install.sh`.

For a quick edit without a commit, rsync works too:

```bash
# from the repo root on the Mac
rsync -av --delete \
      --exclude '.git' --exclude '__pycache__' --exclude 'config.ini' \
      --exclude 'tests/_work' \
      ./ aditya@192.168.1.12:~/stream-server/
ssh aditya@192.168.1.12 'sudo systemctl restart stream-server'
```

`--delete` with those excludes removes stale files on the Pi while leaving
`config.ini` and the `.git` directory alone.

---

## Configuration

Everything lives in `config.ini` (see `config.example.ini` for the annotated
version). The settings worth knowing:

| Setting | Default | What it does |
|---|---|---|
| `paths.library_root` | `~/media/series` | Where converted files go; same as the download folder by default |
| `processing.dry_run` | `false` | When true, logs deletions instead of performing them |
| `processing.delete_orphans` | `true` | Whether files no torrent owns may be deleted |
| `processing.min_free_bytes` | 512 MiB | Floor of free space to keep |
| `processing.size_headroom` | 1.15 | Free space needed = source × this + the floor |
| `processing.flag_codecs` | av1, vc1, mpeg4, … | Served, but labelled "may not play". Omit the line to track the shipped list |
| `processing.quiet_seconds` | 120 | A file must be untouched this long first |
| `metadata.tmdb_api_key` | empty | Movie posters. Prefer the key file below |
| `metadata.tmdb_api_key_file` | `~/.tmdb-key` | Where the key is read from; outside the checkout, so it survives a pull |
| `metadata.subtitle_language` | `en` | Default download language, IETF code |
| `metadata.subtitle_languages` | en, hi, es… | Languages offered in the player menu |
| `metadata.subtitle_providers` | empty | Restrict which subtitle sites are searched |
| `server.max_streams` | 4 | Simultaneous video streams |
| `audio_delay.max_variants` | 2 | Shifted copies kept (each is a full-size duplicate) |

---

## Changing settings after an install

`config.ini` is not in the repository, so `git pull` cannot change a setting
that is already written there. Anything that has to change in an existing
install is migrated instead: the systemd unit runs
`python3 -m stream_server.migrate config.ini` before starting the server.

A migration only ever rewrites a value that is **still a shipped default**. If
you have set it to something of your own it is left exactly as it is, and the
log says so. Each migration is recorded by name under `[meta] applied`, so it
runs once — change a setting back afterwards and it stays changed. The previous
file is kept as `config.ini.before-migration`, and comments are preserved,
because the file is edited line by line rather than through `configparser`
(which discards every comment it reads).

`install.sh` marks all current migrations as applied on a config it has just
written from the example, so a new install is never "migrated" away from
settings it was only just given.

When a migration changes `library_root`, it also **moves** what is already in
the old folder into the new one. The server stops scanning the old location, so
without the move the whole library would vanish from the screen while the files
sat untouched on disk. A file's id comes from its path relative to its root, so
a move that keeps that relative path keeps your watch positions too. Nothing is
ever overwritten: a name already taken in the destination is reported and left
where it is.

### What a `git pull` can and cannot change

| | Updated by `git pull` + restart |
|---|---|
| Code under `stream_server/`, `web/` | Yes |
| `config.ini` settings | Yes, through a migration |
| Files in `library_root` | Moved, if a migration moves the root |
| The installed systemd unit | **No** — re-run `install.sh` |

`systemd/stream-server.service` in the repository is a template. `install.sh`
substitutes into it and copies the result to `/etc/systemd/system/`, so pulling
a change to it does nothing until `install.sh` is run again. That is why
migrations are applied by the server at startup and not from `ExecStartPre`:
the unit is exactly as unreachable as `config.ini`.

```bash
journalctl -u stream-server | grep '^settings:'
```

---

## Where your files end up

By default there is **one copy of each episode, under one folder**:

```
~/media/series/
├── Some.Show.S01.1080p.WEB-DL-GRP/     <- raw download, deleted once converted
└── processed/
    └── Some Show/
        └── Season 01/
            └── Some Show - S01E01 - Title.mp4
```

A finished download is converted into `processed/`, and once that output has
been verified the original is deleted. The torrent is removed through the
qBittorrent API, which takes its data with it.

`processed/` sits **inside** the download folder on purpose: everything lives
under one tree, while raw downloads and tidy named files stay clearly apart. A
destination is always under `processed/` and a source never is, so the two can
never be the same file. The scan knows to skip `processed/` when it looks for
new downloads — without that, every converted file would be indexed twice, once
as a download and once as a library file.

`library_root` is what controls this. Point it at a separate tree — another
disk, say — and converted files go there instead, which is useful but means both
copies exist until the originals are cleaned up. Setting it to exactly
`download_root` also works, but then a converted file and a source file share
one folder and the pipeline has to work harder to tell them apart: a file at its
own destination has to be recognised and left alone, cleanup has to be stopped
from deleting the file it just produced, and a torrent holding its own output
cannot be removed. Those guards are there and tested, but the nested layout
means none of them is ever reached.

Two settings decide whether originals are actually removed:

- `dry_run = true` stops every deletion and logs it instead. Nothing is ever
  removed while it is on, which also means every episode exists twice.
- `delete_orphans = false` keeps the originals of files no torrent owns, even
  after a successful conversion. A torrent you have already removed leaves
  exactly such a file, so this is on by default.

### Watching it before trusting it

Set `dry_run = true`, restart, and read the log:

```bash
journalctl -u stream-server -f | grep 'DRY RUN'
```

```
DRY RUN: would delete 2 original(s) (2.4 GiB) for 'The.Bear.S03.1080p.WEB-DL-NTb'
DRY RUN:   would delete /home/aditya/media/series/The.Bear.S03.../The.Bear.S03E01...mkv
DRY RUN:   would remove torrent a1b2c3d4e5f6 with its files
```

Check the files named are the ones you expect and that the matching MP4s exist,
then set it back to `false` and restart.

Reviewing a group is one-shot: once it is marked `retained` it is never looked
at again. That is right when the reason is a fact about the files — a
conversion failed, an output went missing — and those stay retained until you
clear `jobs.json` by hand.

It is wrong when the reason was only a setting, so a group retained by a dry
run, or by `delete_orphans` being off, is **re-opened at startup** once that
setting changes. Turning dry run off therefore does clean up the originals of
everything already converted, which is what you would expect it to mean.

---

## How titles are worked out

A filename is only one witness, and it is the one most likely to have been
renamed. The server works down a ladder and stops at the first answer:

1. **A manual override** — from the *Fix title* screen or `overrides.json`.
2. **An `.nfo` beside the file** — Kodi XML often carries an IMDb id outright,
   and scene `.nfo` files usually contain one in their ASCII art. Parsed with
   regexes, not an XML parser, because these files are frequently malformed and
   parsing untrusted XML buys an attack surface for nothing.
3. **Container metadata** — `show`, `season_number`, `episode_sort` and `title`
   tags written by Sonarr, Plex, MakeMKV and friends. This is what rescues a
   file renamed to `a3f9c2e1.mkv`.
4. **Filename and folder parsing** — described below.
5. **TVMaze / TMDB** — which also supplies the canonical spelling, so
   `the.ofc.us.s01e01` is displayed as *The Office (US)*.

### The parser

It finds where the *release metadata* starts and cuts there, because in
practically every release name the title comes first. Specifics worth knowing:

- Dots become spaces, except a run of two or more single letters, so
  `S.W.A.T.` survives and `The.Bear` does not.
- A four-digit token is only treated as a year if it is parenthesised or
  something after it is a release marker. `Blade Runner 2049 (2017)` keeps its
  2049; `2012.2009.1080p` gives *2012* released in 2009.
- The episode title is captured separately, so `S01E02.The.Pilot` never
  pollutes the show name used for grouping.
- Season folders (`Season 1`, `S03`, `Staffel 4`), anime group prefixes
  (`[SubsPlease]`), site prefixes (`www.site.com - `) and pack markers
  (`The.Bear.S03`) are all handled.
- Grouping is by a punctuation-free lowercase key, so `The.Office` and
  `The Office` merge into one series.

### When it cannot tell

Every parse gets a confidence score. Hash-like names (`a3f9c2e1`), disc labels
(`VTS_01_1`, `title_t00`), camera names (`IMG_1234`) and generic words
(`movie.mp4`) score low and land in the **Unsorted** row rather than being
guessed at or hidden. Open one and you get the raw filename, the reason it
could not be named, a search against TVMaze/TMDB, and manual fields. Saving
writes an override that beats the parser, survives rescans, and can also be
edited by hand in
`~/.local/share/stream-server/overrides.json`. Unsorted files are still
playable in the meantime.

---

## The processing pipeline

```
discovered → queued → processing → verifying → ready | may not play | failed
                                          │
group: every file verified ──────────────►│ dry run?  log it
                                          │ otherwise remove torrent + data
       anything failed ──────────────────►│ retained, nothing deleted
```

Gates before any work starts:

- qBittorrent reports `progress == 1`
- no `.!qB` or `.part` file, and the file has been untouched for
  `quiet_seconds`
- no *incomplete* torrent claims the path
- free space > `source size × 1.15 + 512 MiB`

Then: **subtitles are saved first**, so a source file is never removed while it
holds the only copy of its subtitles.

What happens next depends on the audio, and only on the audio. The video
stream is never re-encoded in either case, and a browser will demux Matroska
as readily as MP4, so the container alone earns no rewrite:

| Audio | What happens | Cost |
|---|---|---|
| AAC, MP3, FLAC, Opus, Vorbis | moved into the library under its proper name, container and all | a rename: no CPU, no extra space |
| AC3, E-AC3, DTS, TrueHD, anything else | rewritten to MP4 — video copied, audio converted to stereo AAC | reads and writes the whole file, and needs room for both copies at once |

The rewrite path copies the video stream (`-c:v copy`, always) and writes MP4
with `+faststart`. HEVC is tagged `hvc1` rather than ffmpeg's
default `hev1`, which many players refuse even when the hardware decodes HEVC
perfectly well.

Every output is verified with ffprobe — video stream present, audio stream
present if the source had one, duration within 1% — and the outputs are
re-checked for existence at cleanup time. **One failure anywhere in a torrent
means nothing in that torrent is deleted.**

Files in the download root that no torrent accounts for are filed into the
library too, but their originals are kept unless you set
`delete_orphans = true`. Those are the files most likely to be something you
put there yourself.

---

## Using it on a Fire TV

Open `http://192.168.1.12:8000` in Silk. Arrow keys move focus, Enter
activates, Back goes up a level. The focus ring is drawn on `:focus` rather
than `:focus-visible` on purpose: directional focus from a remote does not
satisfy the browser's "visible" heuristic, which would otherwise leave you with
no cursor at all.

**Check `/selftest` first.** The rendering engine behind Silk on Vega OS is not
publicly documented, so rather than guess, that page measures the device: which
codecs it will actually decode, which key codes the remote really sends, and
whether Range seeking works end to end. It takes about a minute and tells you
whether an HEVC title labelled "may not play" will in fact play.

---

## Logs and day-to-day commands

```bash
# follow the log
journalctl -u stream-server -f

# just today, no pager
journalctl -u stream-server --since today --no-pager

# only the interesting lines
journalctl -u stream-server | grep -E 'DRY RUN|deleted|failed|verified'

# service control
sudo systemctl status  stream-server
sudo systemctl restart stream-server
sudo systemctl stop    stream-server

# what the server thinks is going on
curl -s http://localhost:8000/api/status | python3 -m json.tool

# re-index without restarting
curl -s -X POST http://localhost:8000/api/rescan

# index and report without starting the server at all
cd ~/stream-server && python3 -m stream_server --config config.ini --scan-only

# memory actually in use
systemctl status stream-server | grep Memory
```

State lives in `~/.local/share/stream-server/`: `library.json` (rebuildable),
`progress.json` (watch history), `overrides.json` (your manual titles),
`jobs.json` (pipeline state), `metadata.json` (poster lookups). All are written
atomically — temp file, fsync, rename — so a power cut cannot leave half a
file, and a corrupt one is quarantined rather than fatal.

---

## Uninstall

```bash
cd ~/stream-server
./uninstall.sh            # removes the service, keeps your watch history
./uninstall.sh --purge    # also removes state, cache and audio variants
```

Neither form touches `~/media/series` or `~/media/library`.

---

## Tests

```bash
# on the Mac, from the repo root
python3 -m unittest discover -s tests -t .

# one area
python3 -m unittest tests.test_parse -v
```

140 tests, no network access, using small clips generated with ffmpeg and a
fake qBittorrent that records destructive calls instead of making them.

| File | Covers |
|---|---|
| `test_parse.py` | 39 filename cases: scene releases, anime, acronyms, year-shaped titles, folder context, renamed and hash-named files |
| `test_range.py` | `parse_range` plus live HTTP: exact byte windows, open-ended and suffix ranges, 416 with `bytes */size`, HEAD, malformed and multi-range, traversal and symlink escapes, static whitelist |
| `test_safety.py` | The deletion rules: all-verified deletes exactly once, any failure deletes nothing, dry run deletes nothing, missing output at cleanup deletes nothing, incomplete torrents are never queued, low disk blocks the job, HEVC is cleaned up and tagged `hvc1`, orphan retention, subtitles saved before cleanup, no duplicate listings |
| `test_store.py` | Atomic writes, debouncing, corrupt-file recovery, concurrent writers, readers never see a partial file |
| `test_subs.py` | SRT→WebVTT timestamps and encodings, sidecar discovery, bitmap tracks skipped not failed |

---

## What could not be tested without the Pi

Honest list — all of these need the real hardware:

- **Silk on Vega OS**: rendering, and which key codes the remote actually
  sends. `/selftest` is there to answer this in a minute on the device.
- **Wi-Fi throughput** for real 1080p files over 2.4 GHz.
- **The live qBittorrent instance**: the client is tested against a mock, so
  the real 5.x API, its CSRF handling and your actual credentials are unproven.
- **Whether `subliminal` installs on trixie** at all.
- **systemd**: unit activation, `MemoryMax=200M` under a real remux, and
  behaviour next to `qbittorrent-nox`.
- **Idle RSS on ARM**: 27 MB on the Mac, expected to be similar, but unmeasured
  on the Pi.
- **Whether the Fire TV decodes HEVC**, which decides if "may not play" is
  accurate or pessimistic.
- **A real deletion**: the destructive path is exercised against a fake client
  only. The first live run should be watched.

---

## Known limits

- **Storage.** 9 GB does not go far. With `dry_run = true` nothing is ever
  reclaimed, so source and remux are held at once. An audio-delayed copy is a
  full-size duplicate of the video. The UI shows free space; external USB
  storage is the real fix.
- **Bitrate, not CPU, is the streaming limit.** 2.4 GHz Wi-Fi on a Pi Zero 2 W
  realistically gives 10–25 Mbit/s. An 8–12 Mbit/s WEB-DL plays fine; a
  25 Mbit/s BluRay remux will stutter. Since the video is never transcoded,
  that is a source-selection rule, not something the code can fix.
- **Deleting from the UI ignores `dry_run`.** That setting exists so the
  automatic pipeline cannot delete originals unattended. Pressing Delete and
  then confirming it is not unattended, and quietly doing nothing would be
  worse than doing it. If you want the button to be harmless, there isn't a
  setting for that — don't press it.
- **Nothing rescans on a timer.** The library is indexed when the service
  starts and whenever something asks for a rescan. Delete a file from a shell
  and it stays in the grid, unplayable, until a restart or a rescan. Deleting
  through the UI updates the index directly, so this only bites files removed
  behind the server's back.
- **Switching audio track rewrites the file.** A browser is supposed to switch
  audio tracks with `HTMLMediaElement.audioTracks`, which Chromium does not
  implement — and Chromium is what both the Fire TV's Silk and desktop Chrome
  are. So instead of switching inside the player, the server builds a copy
  whose only audio track is the one you picked. After a remux every track is
  already stereo AAC, so that copy is a container rewrite with no re-encoding
  and finishes quickly, but it is not instant and it costs disk space while it
  exists. Only one variant per title is kept.
- **MP4 cannot carry a track's name.** ffmpeg's mov muxer drops a per-track
  title even when it is passed explicitly, so names like "Commentary" are read
  from the source and stored in the index at remux time. Language tags do
  survive. A multi-track MP4 that was put in the library by hand, or processed
  before this existed, lists its tracks by language and layout only — the names
  are not in the file to recover. A rescan cannot bring them back.
- **Old AVI rips will not play.** MPEG-4 Part 2 (XviD/DivX, reported by ffprobe
  as `mpeg4`), WMV, RealVideo and friends mux into MP4 legally and then decode
  in no modern browser. They are flagged "may not play" rather than silently
  served as ready. Since the video is never transcoded, the only fixes are to
  re-source the file in H.264 or to transcode it yourself, once, by hand:

  ```bash
  ffmpeg -i old.avi -c:v libx264 -preset veryslow -crf 20 \
         -c:a aac -ac 2 -b:a 128k -movflags +faststart new.mp4
  ```

  On a Pi Zero 2 W that runs far slower than real time; do it on a laptop.
- **Bitmap subtitles** (PGS, VobSub) are skipped — they would need OCR.
- **No authentication.** The server binds `0.0.0.0:8000` with no login, as
  asked. Worth remembering if the Pi ever gets port-forwarded.
- **Multi-range requests** get the whole file rather than a
  `multipart/byteranges` response. No browser video player asks for them.
