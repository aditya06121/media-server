"""Settings migrations.

config.ini is not in the repository, so a `git pull` cannot change a setting
already written there. These check the two properties that make rewriting
somebody's settings file acceptable: it only touches values still at a shipped
default, and it runs once.
"""

import pathlib
import shutil
import tempfile
import unittest
from pathlib import Path

from stream_server import migrate

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.ini"

# What the project used to ship.  Written out here rather than copied from
# config.example.ini, because the example moves on with the defaults and these
# tests are about migrating away from the old values specifically.
OLD_CONFIG = """[server]
# A comment that must survive.
port = 8000

[paths]
download_root = ~/media/series
library_root = ~/media/library
state_dir = ~/.local/share/stream-server

[processing]
# DRY RUN: deletions are only logged.
dry_run = true
# Orphan originals are kept.
delete_orphans = false
min_free_bytes = 536870912

[metadata]
posters = true
"""


class MigrateCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-migrate-"))
        self.path = self.root / "config.ini"
        self.path.write_text(OLD_CONFIG, encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def value(self, section, key):
        lines = self.path.read_text(encoding="utf-8").splitlines(keepends=True)
        return migrate.read_option(lines, section, key)


class TestApplying(MigrateCase):
    def test_shipped_defaults_are_moved_to_the_new_ones(self):
        migrate.migrate(self.path)
        self.assertEqual(self.value("paths", "library_root"),
                         self.value("paths", "download_root") + "/processed")
        self.assertEqual(self.value("processing", "dry_run"), "false")
        self.assertEqual(self.value("processing", "delete_orphans"), "true")

    def test_the_output_folder_ends_up_inside_the_download_folder(self):
        """Nested on purpose: one tree, but a source and a destination can
        never be the same file."""
        migrate.migrate(self.path)
        download = Path(self.value("paths", "download_root"))
        library = Path(self.value("paths", "library_root"))
        self.assertIn(download, library.parents)
        self.assertNotEqual(download, library)

    def test_running_twice_changes_nothing_further(self):
        migrate.migrate(self.path)
        after_first = self.path.read_text(encoding="utf-8")
        self.assertEqual(migrate.migrate(self.path), [])
        self.assertEqual(self.path.read_text(encoding="utf-8"), after_first)

    def test_a_setting_changed_back_afterwards_stays_changed(self):
        """The record is what stops a migration, not the value."""
        migrate.migrate(self.path)
        lines = self.path.read_text(encoding="utf-8").splitlines(keepends=True)
        migrate.set_option(lines, "processing", "dry_run", "true")
        self.path.write_text("".join(lines), encoding="utf-8")
        migrate.migrate(self.path)
        self.assertEqual(self.value("processing", "dry_run"), "true")

    def test_the_previous_file_is_kept(self):
        migrate.migrate(self.path)
        backup = self.path.with_name("config.ini.before-migration")
        self.assertTrue(backup.is_file())
        self.assertIn("dry_run = true", backup.read_text(encoding="utf-8"))

    def test_every_untouched_setting_is_byte_identical(self):
        before = OLD_CONFIG.splitlines()
        migrate.migrate(self.path)
        after = set(self.path.read_text(encoding="utf-8").splitlines())
        changed = {"library_root = ~/media/library", "dry_run = true",
                   "delete_orphans = false"}
        for line in before:
            if line in changed:
                continue
            self.assertIn(line, after, f"lost line: {line!r}")


class TestTheRealExample(unittest.TestCase):
    """Run against the file install.sh actually copies.

    configparser cannot write a file like this without throwing away every
    comment, and this file is mostly comments, so the line editor has to be
    checked against the genuine article and not only a short sample.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-real-"))
        self.path = self.root / "config.ini"
        shutil.copy2(EXAMPLE, self.path)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_no_comment_is_lost(self):
        before = EXAMPLE.read_text(encoding="utf-8").splitlines()
        migrate.migrate(self.path)
        after = self.path.read_text(encoding="utf-8").splitlines()
        lost = [line for line in before
                if line.startswith("#") and line not in after]
        self.assertEqual(lost, [], "configparser-style comment loss")

    def test_the_shipped_example_needs_no_migrating(self):
        """It already holds the current defaults; a fresh install is done."""
        notes = [n for n in migrate.migrate(self.path) if "->" in n]
        self.assertEqual(notes, [])

    def test_it_still_parses_afterwards(self):
        from stream_server.config import Config
        migrate.migrate(self.path)
        cfg = Config(self.path)
        self.assertFalse(cfg.dry_run)
        # Nested, not the same folder: the layout that needs no special cases.
        self.assertFalse(cfg.single_root)
        self.assertEqual(cfg.library_root.parent, cfg.download_root)


class TestRespectingCustomValues(MigrateCase):
    def _set(self, section, key, value):
        lines = self.path.read_text(encoding="utf-8").splitlines(keepends=True)
        migrate.set_option(lines, section, key, value)
        self.path.write_text("".join(lines), encoding="utf-8")

    def test_a_custom_path_is_left_alone(self):
        self._set("paths", "library_root", "/mnt/usb/films")
        migrate.migrate(self.path)
        self.assertEqual(self.value("paths", "library_root"), "/mnt/usb/films")

    def test_a_custom_path_does_not_block_the_other_changes(self):
        self._set("paths", "library_root", "/mnt/usb/films")
        migrate.migrate(self.path)
        self.assertEqual(self.value("processing", "dry_run"), "false")

    def test_a_setting_already_at_the_new_value_is_not_reported_as_changed(self):
        self._set("processing", "dry_run", "false")
        notes = migrate.migrate(self.path)
        self.assertFalse([n for n in notes if "dry_run" in n and "->" in n])

    def test_a_missing_config_is_not_an_error(self):
        self.assertEqual(migrate.migrate(self.root / "nope.ini"), [])


class TestMarkApplied(MigrateCase):
    def test_marking_changes_no_settings(self):
        before = self.path.read_text(encoding="utf-8")
        migrate.mark_applied(self.path)
        self.assertEqual(self.value("processing", "dry_run"), "true")
        self.assertEqual(self.value("paths", "library_root"), "~/media/library")
        self.assertNotEqual(self.path.read_text(encoding="utf-8"), before)

    def test_a_marked_config_is_never_migrated(self):
        migrate.mark_applied(self.path)
        self.assertEqual(migrate.migrate(self.path), [])
        self.assertEqual(self.value("processing", "dry_run"), "true")

    def test_marking_twice_is_a_no_op(self):
        migrate.mark_applied(self.path)
        self.assertEqual(migrate.mark_applied(self.path), [])


class TestSectionHandling(MigrateCase):
    def test_a_key_is_only_matched_inside_its_own_section(self):
        lines = ["[one]\n", "value = a\n", "[two]\n", "value = b\n"]
        self.assertEqual(migrate.read_option(lines, "two", "value"), "b")
        migrate.set_option(lines, "two", "value", "c")
        self.assertEqual(lines, ["[one]\n", "value = a\n", "[two]\n", "value = c\n"])

    def test_an_absent_key_is_reported_rather_than_invented(self):
        lines = ["[one]\n", "value = a\n"]
        self.assertIsNone(migrate.read_option(lines, "one", "missing"))
        self.assertFalse(migrate.set_option(lines, "one", "missing", "x"))
        self.assertEqual(lines, ["[one]\n", "value = a\n"])

    def test_spacing_is_preserved(self):
        lines = ["[one]\n", "  value   =   a\n"]
        migrate.set_option(lines, "one", "value", "b")
        self.assertEqual(lines[1], "  value   =   b\n")


class TestLibraryRelocation(unittest.TestCase):
    """Moving an already-converted library when library_root changes.

    Without this the server simply stops scanning the old folder, so every
    converted file disappears from the screen while sitting untouched on disk.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ss-reloc-"))
        self.old = self.root / "library"
        self.new = self.root / "series"
        (self.old / "Show" / "Season 01").mkdir(parents=True)
        (self.old / "Show" / "Season 01" / "Show - S01E01.mp4").write_bytes(b"a")
        (self.old / "Film (2020)").mkdir(parents=True)
        (self.old / "Film (2020)" / "Film (2020).mp4").write_bytes(b"b")
        self.new.mkdir(parents=True)
        (self.new / "Some.Torrent.Folder").mkdir()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_everything_is_moved_and_the_structure_is_kept(self):
        migrate.relocate_library(self.old, self.new)
        self.assertTrue((self.new / "Show" / "Season 01" / "Show - S01E01.mp4").is_file())
        self.assertTrue((self.new / "Film (2020)" / "Film (2020).mp4").is_file())
        self.assertFalse(self.old.exists(), "the emptied folder was left behind")

    def test_the_relative_path_is_unchanged(self):
        """Ids are derived from the path relative to the root, so a move that
        keeps that relative path keeps watch positions too."""
        before = (self.old / "Show" / "Season 01" / "Show - S01E01.mp4").relative_to(self.old)
        migrate.relocate_library(self.old, self.new)
        after = (self.new / "Show" / "Season 01" / "Show - S01E01.mp4").relative_to(self.new)
        self.assertEqual(str(before), str(after))

    def test_what_was_already_in_the_new_folder_is_untouched(self):
        migrate.relocate_library(self.old, self.new)
        self.assertTrue((self.new / "Some.Torrent.Folder").is_dir())

    def test_nothing_is_ever_overwritten(self):
        (self.new / "Show").mkdir()
        (self.new / "Show" / "mine.mp4").write_bytes(b"keep")
        notes = migrate.relocate_library(self.old, self.new)
        self.assertTrue((self.old / "Show" / "Season 01" / "Show - S01E01.mp4").is_file(),
                        "a colliding name was moved anyway")
        self.assertEqual((self.new / "Show" / "mine.mp4").read_bytes(), b"keep")
        self.assertTrue(any("already in" in note for note in notes), notes)
        # The folder is not removed while it still holds the skipped item.
        self.assertTrue(self.old.exists())

    def test_the_same_folder_twice_does_nothing(self):
        self.assertEqual(migrate.relocate_library(self.new, self.new), [])

    def test_a_missing_old_folder_is_not_an_error(self):
        self.assertEqual(migrate.relocate_library(self.root / "gone", self.new), [])

    def test_an_empty_old_folder_produces_no_moves(self):
        empty = self.root / "empty"
        empty.mkdir()
        self.assertEqual(migrate.relocate_library(empty, self.new), [])

    def test_the_full_migration_moves_the_library(self):
        """The settings change and the file move are wired together.

        The real migration only fires on the old shipped path, so this stands
        a migration up against the throwaway tree instead of rewriting the
        test's folders to look like someone's home directory.
        """
        config = self.root / "config.ini"
        config.write_text(OLD_CONFIG.replace(
            "download_root = ~/media/series", f"download_root = {self.new}"
        ).replace(
            "library_root = ~/media/library", f"library_root = {self.old}"
        ), encoding="utf-8")

        original = migrate.MIGRATIONS
        migrate.MIGRATIONS = [{
            "id": "test-relocate",
            "summary": "move the library",
            "changes": [migrate.Change("paths", "library_root", str(self.old),
                                       migrate.DOWNLOAD_ROOT)],
        }]
        try:
            notes = migrate.migrate(config)
        finally:
            migrate.MIGRATIONS = original

        self.assertTrue(any("moved" in note for note in notes), notes)
        self.assertTrue((self.new / "Show" / "Season 01" / "Show - S01E01.mp4").is_file())
        lines = config.read_text(encoding="utf-8").splitlines(keepends=True)
        self.assertEqual(migrate.read_option(lines, "paths", "library_root"),
                         str(self.new))

    def test_the_settings_are_written_before_the_files_move(self):
        """If a move is interrupted the files must be findable under the new
        setting, not stranded under the old one."""
        source = pathlib.Path(migrate.__file__).read_text(encoding="utf-8")
        write_at = source.index("os.replace(temp, path)")
        move_at = source.index("notes.extend(relocate_library(")
        self.assertLess(write_at, move_at)
