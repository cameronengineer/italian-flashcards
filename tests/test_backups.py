"""Backup retention: the newest few, plus the first of each recent day."""

import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

from flashcards import backup
from flashcards.backup import expired


def names(paths):
    return sorted(p.name for p in paths)


class RetentionTests(unittest.TestCase):
    today = date(2026, 11, 20)

    def db(self, stamp):
        return Path(f"database.backup.{stamp}_abcd1234.sqlite")

    def test_first_of_each_recent_day_survives_a_busy_day(self):
        files = [self.db(f"20261117_17{m:02d}00") for m in range(5)]  # the day of an upgrade
        files += [self.db(f"20261120_{h:02d}0000") for h in range(8, 20)]  # twelve runs today
        gone = expired(files, keep_last=10, keep_days=14, today=self.today)
        kept = set(files) - set(gone)
        self.assertIn(self.db("20261117_170000"), kept)  # the state before that day
        self.assertIn(self.db("20261120_080000"), kept)
        self.assertEqual(len(kept), 12)  # newest ten + the first of each of the two days
        self.assertNotIn(self.db("20261117_170400"), kept)

    def test_days_outside_the_window_go(self):
        files = [self.db("20261001_090000"), self.db("20261120_090000")]
        self.assertEqual(names(expired(files, keep_last=1, keep_days=14, today=self.today)), [files[0].name])

    def test_anki_names_and_unknown_files(self):
        files = [Path(f"collection.User_1.2026111{d}_120000.zip") for d in range(7, 10)] + [Path("notes.txt")]
        gone = expired(files, keep_last=1, keep_days=0, today=self.today)
        self.assertEqual(
            names(gone), ["collection.User_1.20261117_120000.zip", "collection.User_1.20261118_120000.zip"]
        )


class SnapshotTests(unittest.TestCase):
    """The backups hold the data, and a bad one never pushes out a good one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "database.sqlite"
        for target, value in (
            ("paths.DB_PATH", self.db),
            ("paths.BACKUPS_DIR", self.root / "backups"),
            ("ANKI_DIR", self.root / "Anki2"),
        ):
            patcher = patch(f"flashcards.backup.{target}", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.live = sqlite3.connect(self.db)
        self.addCleanup(self.live.close)
        self.live.execute("PRAGMA journal_mode=WAL")
        self.live.execute("CREATE TABLE identity(key TEXT, note_id INTEGER)")
        self.live.execute("INSERT INTO identity VALUES('vocab:x:0', 10)")
        self.live.commit()  # still in the -wal file: the connection stays open

    def test_a_backup_holds_what_was_just_written(self):
        saved = backup.snapshot()
        with closing(sqlite3.connect(saved)) as copy:
            self.assertEqual(copy.execute("SELECT * FROM identity").fetchall(), [("vocab:x:0", 10)])
        self.assertIsNone(backup.snapshot())  # nothing changed: no second copy
        self.live.execute("UPDATE identity SET note_id=11")
        self.live.commit()
        self.assertIsNotNone(backup.snapshot())

    def test_a_damaged_database_stops_the_run_and_keeps_the_old_backups(self):
        self.live.execute("CREATE TABLE big(t TEXT)")
        self.live.executemany("INSERT INTO big VALUES(?)", [(f"{i:0400}",) for i in range(500)])
        self.live.commit()
        good = backup.snapshot()
        self.live.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.live.close()
        data = bytearray(self.db.read_bytes())
        data[4096 * 6 : 4096 * 9] = b"\xff" * 4096 * 3
        self.db.write_bytes(data)
        with self.assertRaises((RuntimeError, sqlite3.DatabaseError)):
            backup.snapshot()
        self.assertEqual(list((self.root / "backups").glob("*.sqlite")), [good])

    def test_the_anki_backup_opens_with_its_notes_and_reviews(self):
        folder = self.root / "Anki2" / "User 1"
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(folder / "collection.anki2")) as anki:
            anki.execute("CREATE TABLE notes(id INTEGER, flds TEXT)")
            anki.execute("CREATE TABLE revlog(id INTEGER, cid INTEGER)")
            anki.execute("INSERT INTO notes VALUES(1, 'la casa')")
            anki.execute("INSERT INTO revlog VALUES(5, 10)")
            anki.commit()
        saved = backup.before_anki("User 1")
        with zipfile.ZipFile(saved) as z:
            z.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(self.root / "collection.anki2")) as copy:
            self.assertEqual(copy.execute("SELECT * FROM notes").fetchall(), [(1, "la casa")])
            self.assertEqual(copy.execute("SELECT * FROM revlog").fetchall(), [(5, 10)])

    def test_the_second_copy_holds_backups_and_media_and_only_adds(self):
        disk = self.root / "disk"
        folders = {}
        for name in ("AUDIO_DIR", "IMAGE_DIR", "AUDIO_DIR_COMPRESSED", "IMAGE_DIR_COMPRESSED"):
            folders[name] = self.root / "media" / name.lower()
            folders[name].mkdir(parents=True)
            (folders[name] / "a.bin").write_bytes(name.encode())
            patcher = patch(f"flashcards.backup.paths.{name}", folders[name])
            patcher.start()
            self.addCleanup(patcher.stop)
        saved = backup.snapshot()
        cfg = replace(backup.settings.backups, mirror_dir=str(disk / "flashcards"))
        with patch.object(backup, "settings", replace(backup.settings, backups=cfg)):
            self.assertIn("isn't available", backup.mirror())  # not connected: nothing is created
            self.assertFalse(disk.exists())
            disk.mkdir()
            self.assertIn("5 new files", backup.mirror())
            self.assertIn("up to date", backup.mirror())
            (folders["AUDIO_DIR"] / "a.bin").unlink()
            (folders["AUDIO_DIR"] / "b.bin").write_bytes(b"new")
            self.assertIn("1 new files", backup.mirror())
        copy = disk / "flashcards"
        self.assertEqual((copy / "database" / saved.name).read_bytes(), saved.read_bytes())
        self.assertEqual({p.name for p in (copy / "media" / "audio_dir").iterdir()}, {"a.bin", "b.bin"})

    def test_anki_is_not_changed_when_it_cannot_be_backed_up(self):
        with self.assertRaisesRegex(RuntimeError, "nothing was changed in Anki"):
            backup.before_anki("Another profile")


if __name__ == "__main__":
    unittest.main()
