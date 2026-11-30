import json

import pytest

from gpu_console import storage
from gpu_console.application import instance_quotes, watches
from gpu_console.application.notifications import list_notifications
from gpu_console.application.tasks import TaskStore, insert_run
from gpu_console.storage import maintenance, migration


NOW = 1_800_000_000
SCOPE = {"region": "r1", "zone": "z1"}
COMPUTE = {"gpu_model": "RTX4090", "gpu": 1, "cpu": 16, "memory_gb": 64, "charge_type": "Postpay"}
SYSTEM_DISK = {"purpose": "system", "type": "CLOUD_SSD", "size_gb": 80}
RELEASE_PURCHASE = COMPUTE | {
    "zones": [SCOPE | {"resolved_disks": [SYSTEM_DISK]}], "disks": [SYSTEM_DISK],
    "zone_storage": [SCOPE | {"disks": [SYSTEM_DISK]}], "image_id": "img-1",
    "cpu_platform": "Amd/Auto", "cpu_auto": True, "skip_if_match": False, "purchase_limit": 1,
}


def migrate_history(release_db, tmp_path):
    backup = tmp_path / "history-backup.sqlite3"
    candidate = tmp_path / "history-candidate.sqlite3"
    maintenance.backup(release_db, backup)
    report = migration.migrate(backup, candidate)
    assert report["ready"], report["blockers"]
    return candidate


def test_migration_preserves_stock_history_and_only_adds_verified_inventory_links(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    snapshot = {
        "kind": "stock", "name": "库存任务", "project_id": "p1", "channels": ["site"], "window_seconds": 600,
        "config": COMPUTE | {"zones": [SCOPE, {"region": "r2", "zone": "z2"}]},
    }
    scope_only = {"zone": SCOPE["zone"], "checked_at": NOW - 120}
    other_project = scope_only | {"spec": COMPUTE | SCOPE | {"project_id": "p2"}}
    ambiguous = snapshot | {"config": snapshot["config"] | {"zones": [SCOPE, SCOPE | {"region": "r2"}]}}
    cases = ((snapshot, scope_only, True), (snapshot, other_project, False), (ambiguous, scope_only, False))
    original = {}
    with storage.connect(release_db) as conn:
        for run_snapshot, evidence, verified in cases:
            run = insert_run(conn, run_snapshot, NOW - 180, NOW - 120, state="succeeded")
            run_id = run["id"]
            payload = {"run_id": run_id, "project_id": "p1", "title": "库存任务", "message": "检测到目标规格可开"}
            conn.execute("UPDATE task_runs SET result=? WHERE id=?", (json.dumps(evidence), run_id))
            conn.execute("""INSERT INTO notifications(event_id,channel,payload,state,created_at,next_at)
                            VALUES (?,'site',?,'delivered',?,?)""",
                         (run_id + ":result", json.dumps(payload), NOW - 120, NOW - 120))
            original[run_id] = run_snapshot, evidence, payload, verified

    candidate = migrate_history(release_db, tmp_path)
    key = watches.catalog_spec_id(COMPUTE | SCOPE)
    store = TaskStore(candidate)
    with storage.connect(candidate) as conn:
        page = list_notifications(conn, limit=10, channel="site", project_id="p1", event_type="stock",
                                  event_id=None, cursor=None)
    assert len(page["items"]) == len(original)
    for notice in page["items"]:
        run_id = notice["payload"]["run_id"]
        run_snapshot, evidence, payload, verified = original[run_id]
        run = store.get_run(run_id)
        assert run["snapshot"] == run_snapshot and notice["payload"] == payload
        if verified:
            assert run["result"] == evidence | SCOPE | {"catalog_spec_id": key}
            assert notice["business"]["destination"] == {"page": "inventory", "project_id": "p1", "catalog_spec_id": key}
        else:
            assert run["result"] == evidence
            assert notice["business"]["destination"] == {"page": "tasks", "project_id": "p1", "run_id": run_id}


def test_migration_preserves_consumed_quote_readback_and_idempotency(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    config = RELEASE_PURCHASE | {"cpu_locked": True}
    snapshot = {
        "kind": "acquire", "name": "立即创建实例", "project_id": "p1", "channels": ["site"],
        "config": config | {"max_price": "2.5"}, "instance_quote_id": "quote-1", "window_seconds": 120,
    }
    with storage.connect(release_db) as conn:
        run = insert_run(conn, snapshot, NOW - 600, NOW - 480, state="succeeded", request_id="action:purchase-1")
        conn.execute("""INSERT INTO instance_quotes(id,project_id,config,state,created_at,quoted_at,expires_at,price,run_id)
                        VALUES ('quote-1','p1',?,'ready',?,?,?,'2.5',?)""",
                     (json.dumps(config), NOW - 660, NOW - 600, NOW - 300, run["id"]))
        conn.execute("""INSERT INTO instance_quotes(id,project_id,config,state,created_at)
                        VALUES ('unconsumed','p1','{}','queued',?)""", (NOW - 120,))

    candidate = migrate_history(release_db, tmp_path)
    with storage.connect(candidate) as conn:
        quote = instance_quotes.view(instance_quotes.get(conn, "quote-1"), NOW)
        with pytest.raises(KeyError):
            instance_quotes.get(conn, "unconsumed")
    assert quote["state"] == "used" and quote["price"] == "2.5" and quote["run_id"] == run["id"]
    assert quote["spec"] == COMPUTE | SCOPE | {"cpu_platform": "Amd/Auto", "image_id": "img-1", "disks": [SYSTEM_DISK]}
    replay = TaskStore(candidate).submit_purchase("quote-1", "purchase-1")
    assert replay["id"] == run["id"] and replay["snapshot"] == snapshot


def test_migration_carries_forward_the_confirmed_idle_latch(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    started_at, first_idle_at = NOW - 3600, NOW - 1800
    with storage.connect(release_db) as conn:
        conn.executemany("INSERT INTO idle_state VALUES ('p1',?,?,?,?,?,?)", (
            ("confirmed", started_at, NOW - 1, first_idle_at, '["GPU-1"]', 1),
            ("unknown", started_at, NOW - 1, None, '["GPU-1"]', 1),
        ))
    candidate = migrate_history(release_db, tmp_path)
    with storage.connect(candidate) as conn:
        [latch] = conn.execute("SELECT instance_id,episode_at FROM idle_episodes").fetchall()
        assert tuple(latch) == ("confirmed", first_idle_at)
        assert "notified" not in {row["name"] for row in conn.execute("PRAGMA table_info(idle_state)")}


def test_migration_marks_template_review_only_when_no_operation_was_sent(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    definition = {
        "kind": "acquire", "name": "采购任务", "project_id": "p1", "channels": ["site"], "window_seconds": 600,
        "schedule": {"type": "once", "at": NOW - 900}, "config": RELEASE_PURCHASE | {"max_price": "2.5"},
    }
    snapshot = definition | {"id": "task-1", "template_id": "removed-template", "template_version": 1}
    catalog = SCOPE | {
        "gpu_model": COMPUTE["gpu_model"], "instance_type": "uhost",
        "specs": [{"gpu": 1, "cpu": 16, "memory_gb": 64, "cpu_platforms": ["Amd/Auto"]}],
        "disks": [{"purpose": "system", "type": "CLOUD_SSD", "default_size_gb": 80}],
    }
    with storage.connect(release_db) as conn:
        conn.executemany("INSERT INTO snapshots VALUES (?,'',?,?,NULL)", (
            ("projects", json.dumps([{"id": "p1"}]), NOW), ("catalog", json.dumps([catalog]), NOW),
        ))
        conn.execute("""INSERT INTO tasks(id,project_id,status,version,definition,created_at,updated_at)
                        VALUES ('task-1','p1','completed',1,?,?,?)""", (json.dumps(definition), NOW - 900, NOW - 750))
        blocked = insert_run(conn, snapshot, NOW - 900, NOW - 750, state="manual_review")
        sent = insert_run(conn, snapshot, NOW - 850, NOW - 700, state="manual_review")
        conn.execute("""INSERT INTO task_operations(run_id,project_id,action,state,data,created_at,updated_at)
                        VALUES (?,'p1','create','accepted','{}',?,?)""", (sent["id"], NOW - 800, NOW - 750))

    store = TaskStore(migrate_history(release_db, tmp_path))
    task_issue = store.get_run(blocked["id"])
    operation_issue = store.get_run(sent["id"])
    assert task_issue["snapshot"] == snapshot and operation_issue["snapshot"] == snapshot
    assert task_issue["result"]["task_config_issue"] is True
    assert task_issue["business"]["destination"]["task_id"] == "task-1"
    assert operation_issue["result"] == {}
    assert operation_issue["business"]["destination"]["run_id"] == sent["id"]
