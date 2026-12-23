import sqlite3
import tempfile
import unittest
from pathlib import Path

from aetherforge.backup import backup_sqlite, verify_sqlite_backup
from aetherforge.store import StateStore


class BackupTests(unittest.TestCase):
    def test_backup_is_integrity_checked_and_verifiable(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "state.sqlite"
            destination = Path(directory) / "backups" / "state-backup.sqlite"
            store = StateStore(source)
            store.close()

            created = backup_sqlite(source, destination)
            verified = verify_sqlite_backup(destination)

        self.assertEqual(created["integrity"], "ok")
        self.assertEqual(created["sha256"], verified["sha256"])
        self.assertGreater(created["size_bytes"], 0)

    def test_backup_refuses_to_overwrite_an_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "state.sqlite"
            destination = Path(directory) / "backup.sqlite"
            store = StateStore(source)
            store.close()
            destination.write_bytes(b"keep this")

            with self.assertRaises(FileExistsError):
                backup_sqlite(source, destination)

            self.assertEqual(destination.read_bytes(), b"keep this")

    def test_verification_rejects_non_database_files(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "not-a-database.sqlite"
            path.write_text("not sqlite", encoding="utf-8")

            with self.assertRaises(sqlite3.DatabaseError):
                verify_sqlite_backup(path)


if __name__ == "__main__":
    unittest.main()
