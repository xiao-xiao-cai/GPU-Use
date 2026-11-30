import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE
from sys import executable

import pytest

from gpu_console import storage
from gpu_console.application.tasks import TaskStore
from gpu_console.storage import maintenance


def test_restore_blocks_writes_and_never_replays_historical_trigger(tmp_path, monkeypatch):
    db = tmp_path / "app" / "console.sqlite3"
    backup = tmp_path / "copies" / "before.sqlite3"
    storage.initialize(db)
    moment = 1000
    monkeypatch.setattr(storage, "now", lambda: moment)
    store = TaskStore(db, clock=lambda: moment)
    task = store.create_task({
        "name": "巡检", "project_id": "test", "kind": "inspection",
        "schedule": {"type": "interval", "at": 1100, "interval_seconds": 100},
        "window_seconds": 50,
    })
    with maintenance.process_lock(db.parent, ".maintenance.lock", shared=True):
        assert maintenance.backup(db, backup) == 1000
        with pytest.raises(ValueError, match="正在使用"):
            maintenance.restore(db, backup)
    assert backup.stat().st_mode & 0o777 == 0o600
    moment = 1270
    assert maintenance.restore(db, backup) == (1000, 1270)
    assert store.enqueue_due() == 0
    assert store.get_task(task["id"])["next_at"] == 1300
    assert store.list_runs()[0]["state"] == "missed"
    with storage.connect(db) as conn:
        assert storage.get_settings(conn)["restore_gate"]
    maintenance.confirm_restore(db, "模拟核对完成")
    with storage.connect(db) as conn:
        assert not storage.get_settings(conn)["restore_gate"]
        assert conn.execute("SELECT reviewed_at FROM recovery_log").fetchone()[0] == 1270


def test_current_schema_initialization_publishes_once(tmp_path):
    db = tmp_path / "shared" / "console.sqlite3"
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(storage.initialize, [db] * 12))
    with storage.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        conn.execute("INSERT INTO administrators VALUES (1, 'operator', 'fixture-hash')")
    storage.initialize(db)
    with storage.connect(db) as conn:
        assert conn.execute("SELECT username FROM administrators").fetchone()[0] == "operator"


def test_migration_cli_rehearses_install_readback_and_paired_rollback(release_db, tmp_path, monkeypatch):
    def run(*args):
        return subprocess.run(
            [executable, "-m", "gpu_console.cli", "migrate-db", *map(str, args)],
            capture_output=True, text=True, check=False, timeout=15,
        )

    monkeypatch.setenv("GPU_DATA_DIR", str(release_db.parent))
    preflight = tmp_path / "preflight.sqlite3"
    final = tmp_path / "before-cutover.sqlite3"
    candidate = tmp_path / "candidate.sqlite3"
    now = storage.now()
    task = {"name": "关机预约", "kind": "shutdown", "project_id": "p1", "config": {
        "region": "r1", "zone": "z1", "instance_id": "i1",
    }, "schedule": {"type": "once", "at": now + 1200 + 3600}}
    with storage.connect(release_db) as conn:
        conn.execute("INSERT INTO administrators VALUES (1, 'operator', 'fixture-hash')")
        conn.execute("INSERT INTO tasks VALUES ('task-1','p1','active',1,?,?,?,?,NULL,NULL)",
                     (json.dumps(task), now + 1200 + 3600, now, now))
    with pytest.raises(ValueError, match="数据库结构与当前服务不匹配"):
        storage.initialize(release_db)
    maintenance.backup(release_db, preflight)
    preflight_hash = sha256(preflight.read_bytes()).hexdigest()

    blocked = run("--source", preflight, "--check", "--hold-seconds", 1800)
    assert blocked.returncode == 1
    assert json.loads(blocked.stdout)["blockers"][0]["id"] == "task-1"
    assert json.loads(run("--source", preflight, "--check").stdout)["ready"]
    assert run("--source", preflight, "--output", candidate).returncode == 0
    assert S_IMODE(candidate.stat().st_mode) == 0o600
    assert run("--source", preflight, "--output", candidate).returncode == 1
    assert run("--source", preflight, "--output", Path(str(release_db) + "-wal")).returncode == 1
    assert sha256(preflight.read_bytes()).hexdigest() == preflight_hash

    with maintenance.process_lock(release_db.parent, ".maintenance.lock", shared=True):
        assert "数据目录正在使用" in run("--install", final).stderr
    assert not final.exists()
    blocked = run("--install", tmp_path / "blocked.sqlite3", "--hold-seconds", 1800)
    assert blocked.returncode == 1 and not json.loads(blocked.stdout)["ready"]
    with storage.connect(release_db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        conn.execute("UPDATE tasks SET status='paused' WHERE id='task-1'")
    installed = run("--install", final, "--hold-seconds", 1800)
    assert installed.returncode == 0, installed.stderr
    assert json.loads(installed.stdout)["ready"] and S_IMODE(final.stat().st_mode) == 0o600
    assert all(not Path(str(release_db) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    assert run("--install", tmp_path / "second.sqlite3").returncode == 1
    storage.initialize(release_db)
    with maintenance.process_lock(release_db.parent, ".maintenance.lock", shared=True):
        assert json.loads(run("--resume-check").stdout)["ready"]
        assert "数据目录正在使用" in run("--rollback", final).stderr
    assert "本次切换" in run("--rollback", preflight).stderr

    with storage.connect(release_db) as conn:
        conn.execute("UPDATE tasks SET status='active',next_at=? WHERE id='task-1'", (now,))
        storage.record_status(conn, "cloud", False)
    assert json.loads(run("--resume-check").stdout)["blockers"][0]["id"] == "task-1"
    assert "后台已启动" in run("--rollback", final).stderr
    with storage.connect(release_db) as conn:
        conn.execute("DELETE FROM system_status")
    assert run("--rollback", final).returncode == 0
    with storage.connect(release_db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT status FROM tasks WHERE id='task-1'").fetchone()[0] == "paused"
        assert conn.execute("SELECT username FROM administrators").fetchone()[0] == "operator"
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='gpu_backup_metadata'").fetchone()
