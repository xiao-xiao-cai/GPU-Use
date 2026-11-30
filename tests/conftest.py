from pathlib import Path

import pytest

from gpu_console import storage


@pytest.fixture
def release_db(tmp_path):
    """Initialize a synthetic database with the published v0.30.5 table definitions."""
    path = tmp_path / "release" / "console.sqlite3"
    path.parent.mkdir()
    schema = Path(__file__).with_name("fixtures") / "sqlite-v0.30.5.sql"
    with storage.connect(path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(schema.read_text(encoding="utf-8"))
    return path
