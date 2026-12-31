"""One-time settings migrations, applied before the service starts.

config.ini lives on the machine and is deliberately not in the repository, so
`git pull` cannot change a setting that is already written there.  Anything
that has to change in an existing install has to be migrated, which is why the
systemd unit runs this first.

Two rules keep it from being surprising:

* A migration only rewrites a value that is still the one the project used to
  ship.  Anything set to something of your own is left exactly as it is.
* Each migration is recorded by name under [meta], so it runs once.  Change a
  setting back afterwards and it stays changed.

The file is edited line by line rather than through configparser, which does
not preserve comments - and this file is mostly comments.
"""

import logging
import os
import re
import shutil
import sys
from pathlib import Path

log = logging.getLogger("migrate")

DOWNLOAD_ROOT = object()      # sentinel: "whatever download_root is set to"
PROCESSED_SUBDIR = object()   # sentinel: "a 'processed' folder inside it"


class Change:
    def __init__(self, section, key, was, now):
        self.section = section
        self.key = key
        self.was = was
        self.now = now


MIGRATIONS = [
    {
        "id": "single-copy-in-download-folder",
        "summary": ("keep finished files in a 'processed' folder beside the "
                    "downloads and delete the originals, so each episode "
                    "exists once"),
        "changes": [
            Change("paths", "library_root", "~/media/library", PROCESSED_SUBDIR),
            Change("processing", "dry_run", "true", "false"),
            # Without this, a file no torrent owns is converted and then the
            # original is kept anyway, which is two copies again - and files
            # whose torrent has already been removed are exactly the common
            # case.
            Change("processing", "delete_orphans", "false", "true"),
        ],
    },
]


def _sections(lines):
    """Yield (index, section_name, line) with the section each line sits in."""
    current = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1].strip().lower()
            yield index, current, line
            continue
        yield index, current, line


def read_option(lines, section, key):
    pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=(.*)$")
    for _, current, line in _sections(lines):
        if current != section.lower():
            continue
        match = pattern.match(line.rstrip("\n"))
        if match:
            return match.group(1).strip()
    return None


def set_option(lines, section, key, value):
    """Rewrite one key's value in place.  Returns True if the file changed."""
    pattern = re.compile(r"^(\s*)" + re.escape(key) + r"(\s*)=(\s*)(.*?)\s*$")
    for index, current, line in _sections(lines):
        if current != section.lower():
            continue
        match = pattern.match(line.rstrip("\n"))
        if match:
            lines[index] = f"{match.group(1)}{key}{match.group(2)}={match.group(3)}{value}\n"
            return True
    return False


def applied_ids(lines):
    raw = read_option(lines, "meta", "applied") or ""
    return [part.strip() for part in raw.split(",") if part.strip()]


def record_applied(lines, ids):
    value = ", ".join(ids)
    if set_option(lines, "meta", "applied", value):
        return
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.extend([
        "\n",
        "[meta]\n",
        "# Settings migrations already applied, by name.  Managed by the\n",
        "# server; remove a name only if you want it applied again.\n",
        f"applied = {value}\n",
    ])


def relocate_library(old_root, new_root):
    """Move an already-converted library into its new location.

    Changing library_root changes where converted files are looked for.
    Anything already produced sits in the old folder, which the server stops
    scanning, so without this the entire library would disappear from the
    screen while the files sat untouched on disk.

    A file's id is derived from its path *relative to its root*, so moving
    `<old>/Show/Season 01/x.mp4` to `<new>/Show/Season 01/x.mp4` leaves the id
    unchanged - watch positions and resume points survive the move.

    Nothing is ever overwritten: a name already taken in the new folder is
    reported and left where it is.
    """
    old_root = Path(os.path.expanduser(str(old_root)))
    new_root = Path(os.path.expanduser(str(new_root)))
    notes = []
    try:
        if not old_root.is_dir() or old_root.resolve() == new_root.resolve():
            return notes
    except OSError:
        return notes

    try:
        entries = sorted(old_root.iterdir())
    except OSError as exc:
        return [f"could not read {old_root}: {exc}"]
    if not entries:
        return notes

    new_root.mkdir(parents=True, exist_ok=True)
    moved = 0
    for entry in entries:
        target = new_root / entry.name
        if target.exists():
            notes.append(f"left {entry.name} in {old_root}: "
                         f"something of that name is already in {new_root}")
            continue
        try:
            shutil.move(str(entry), str(target))
        except (OSError, shutil.Error) as exc:
            notes.append(f"could not move {entry.name}: {exc}")
            continue
        moved += 1
    if moved:
        notes.append(f"moved {moved} item(s) from {old_root} into {new_root}")
    try:
        if not any(old_root.iterdir()):
            old_root.rmdir()
            notes.append(f"removed the now-empty {old_root}")
    except OSError:
        pass
    return notes


def migrate(path):
    """Apply any outstanding migrations to config.ini.  Returns what changed."""
    path = Path(path)
    if not path.is_file():
        log.info("no config at %s; nothing to migrate", path)
        return []

    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    done = applied_ids(lines)
    notes = []
    changed = False
    pending_moves = []

    for migration in MIGRATIONS:
        if migration["id"] in done:
            continue
        for change in migration["changes"]:
            want = change.now
            if want in (DOWNLOAD_ROOT, PROCESSED_SUBDIR):
                download_root = read_option(lines, "paths", "download_root")
                if not download_root:
                    continue
                want = download_root.rstrip("/")
                if change.now is PROCESSED_SUBDIR:
                    want = want + "/processed"
            current = read_option(lines, change.section, change.key)
            if current is None:
                continue
            if current == want:
                continue
            if current != change.was:
                notes.append(
                    f"{change.section}.{change.key} is {current!r}, not the old "
                    f"default {change.was!r} - left alone")
                continue
            if set_option(lines, change.section, change.key, want):
                notes.append(f"{change.section}.{change.key}: {current} -> {want}")
                changed = True
                if change.section == "paths" and change.key == "library_root":
                    pending_moves.append((current, want))
        done.append(migration["id"])
        changed = True
        notes.append(f"applied migration {migration['id']}: {migration['summary']}")

    if not changed:
        return []

    record_applied(lines, done)
    backup = path.with_name(path.name + ".before-migration")
    if not backup.exists():
        shutil.copy2(path, backup)
        notes.append(f"kept a copy of the previous settings at {backup}")

    temp = path.with_name("." + path.name + ".migrating")
    temp.write_text("".join(lines), encoding="utf-8")
    os.replace(temp, path)

    # Only after the settings are safely written: if this is interrupted the
    # files are findable under the new setting, not stranded under the old one.
    for old_root, new_root in pending_moves:
        notes.extend(relocate_library(old_root, new_root))
    return notes


def mark_applied(path):
    """Record every migration as done without changing a thing.

    install.sh calls this on a config it has just written from the example,
    which already holds the current defaults.  Without it a brand new install
    would be "migrated" on its first start, away from settings it had only
    just been given.
    """
    path = Path(path)
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    done = applied_ids(lines)
    missing = [m["id"] for m in MIGRATIONS if m["id"] not in done]
    if not missing:
        return []
    record_applied(lines, done + missing)
    temp = path.with_name("." + path.name + ".migrating")
    temp.write_text("".join(lines), encoding="utf-8")
    os.replace(temp, path)
    return missing


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    argv = list(sys.argv[1:] if argv is None else argv)
    mark = "--mark-applied" in argv
    argv = [a for a in argv if not a.startswith("--")]
    default = Path(__file__).resolve().parent.parent / "config.ini"
    path = Path(argv[0]) if argv else default
    if mark:
        for name in mark_applied(path):
            log.info("settings: migration %s marked as already applied", name)
        return 0
    for note in migrate(path):
        log.info("settings: %s", note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
