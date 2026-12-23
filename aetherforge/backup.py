"""Verified SQLite backup and integrity-check utilities for local PAPER state."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from .config import ROOT

REQUIRED_TABLES = {"trades", "system_events", "strategy_runtime", "account_leases"}


def _readonly_connection(path: Path) -> sqlite3.Connection:
    uri_path = quote(path.resolve().as_posix(), safe="/:")
    return sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True)


def verify_sqlite_backup(path: Path) -> dict[str, object]:
    if not path.is_file():
        raise FileNotFoundError(f"backup file does not exist: {path}")
    with closing(_readonly_connection(path)) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise RuntimeError(f"SQLite integrity check failed: {integrity[0] if integrity else 'no result'}")
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        missing = REQUIRED_TABLES - tables
        if missing:
            raise RuntimeError("SQLite backup is missing required tables: " + ", ".join(sorted(missing)))
    return {
        "path": str(path.resolve()),
        "size_bytes": path.stat().st_size,
        "sha256": _sha256_file(path),
        "integrity": "ok",
        "required_tables": sorted(REQUIRED_TABLES),
    }


def backup_sqlite(source: Path, destination: Path) -> dict[str, object]:
    if not source.is_file():
        raise FileNotFoundError(f"SQLite source does not exist: {source}")
    source_resolved = source.resolve()
    destination_resolved = destination.resolve()
    if source_resolved == destination_resolved:
        raise ValueError("backup destination must differ from the source database")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f"refusing to overwrite existing backup: {destination}")

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=destination.name + ".",
            suffix=".tmp",
            dir=destination.parent,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
        with closing(sqlite3.connect(str(source_resolved))) as source_db:
            with closing(sqlite3.connect(str(temporary_path))) as backup_db:
                source_db.backup(backup_db)
        verify_sqlite_backup(temporary_path)
        if destination.exists():
            raise FileExistsError(f"refusing to overwrite existing backup: {destination}")
        os.rename(temporary_path, destination)
        temporary_path = None
        return verify_sqlite_backup(destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or verify an AetherForge local SQLite backup.")
    parser.add_argument("--verify", type=Path, help="verify an existing backup without modifying it")
    parser.add_argument("--source", type=Path, default=ROOT / "aetherforge.db")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "backups")
    args = parser.parse_args()
    if args.verify:
        result = verify_sqlite_backup(args.verify)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        result = backup_sqlite(args.source, args.output_dir / f"aetherforge-{stamp}.sqlite")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
