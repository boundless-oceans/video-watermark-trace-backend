"""SQLite connection and shared asset schema."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path


@contextmanager
def open_database(data_dir: Path) -> Iterator[sqlite3.Connection]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / "assets.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        db.execute("""
            CREATE TABLE IF NOT EXISTS assets (
                asset_id TEXT PRIMARY KEY, purpose TEXT NOT NULL, account_id TEXT NOT NULL,
                filename TEXT NOT NULL, size_bytes INTEGER NOT NULL, codec TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)
        yield db
