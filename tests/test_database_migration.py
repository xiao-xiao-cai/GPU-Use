import json

import pytest

from capacity_fixtures import record_capacity
from gpu_console import storage
from gpu_console.application import availability as inventory, instance_reads, watches
from gpu_console.application.tasks import TaskStore, insert_run
from gpu_console.config import Config
from gpu_console.domain.billing import Order
from gpu_console.mcp import auth, common
from gpu_console.storage import (
    availability, availability_rollups, billing, dashboard_cost, dashboard_cost_rollups, dashboard_usage,
    instance_assets, maintenance, migration, refresh,
)


NOW = 1_800_000_000
FIRST = {"region": "cn-wlcb", "zone": "cn-wlcb-01"}
SECOND = {"region": "cn-sh2", "zone": "cn-sh2-02"}
COMPUTE = {"gpu_model": "RTX4090", "gpu": 1, "cpu": 16, "memory_gb": 64, "charge_type": "Postpay"}
PROJECTS = [{"id": "p1", "name": "项目一"}, {"id": "p2", "name": "项目二"}]


def directory(location, size=80):
    return location | {
        "gpu_model": COMPUTE["gpu_model"], "instance_type": "uhost",
        "specs": [{"gpu": 1, "cpu": 16, "memory_gb": 64, "cpu_platforms": ["Amd/Auto"]}],
        "disks": [
            {"purpose": "system", "type": "CLOUD_SSD", "default_size_gb": size},
            {"purpose": "data", "type": "CLOUD_SSD", "min_size_gb": 20, "max_size_gb": 100},
        ],
    }


def seed_directory(conn, catalog):
    conn.executemany("INSERT INTO snapshots VALUES (?,'',?,?,NULL)", (
        ("projects", json.dumps(PROJECTS), NOW), ("catalog", json.dumps(catalog), NOW),
    ))


def convert(release_db, tmp_path):
    backup = tmp_path / "release-backup.sqlite3"
    output = tmp_path / "candidate" / "console.sqlite3"
    maintenance.backup(release_db, backup)
    before = backup.read_bytes()
    report = migration.migrate(backup, output)
    assert report["ready"], report["blockers"]
    assert backup.read_bytes() == before
    return output


def test_migration_preserves_task_priority_storage_and_refresh_scope(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    boot_disks = [{"purpose": "system", "type": "CLOUD_SSD", "size_gb": size} for size in (80, 120)]
    data = {"purpose": "data", "type": "CLOUD_SSD", "size_gb": 64}
    chosen = [SECOND, FIRST]
    locations = [(SECOND, [boot_disks[1], data]), (FIRST, [boot_disks[0]])]
    per_zone = [location | {"disks": disks} for location, disks in locations]
    current = COMPUTE | {"zones": chosen, "zone_storage": per_zone, "image_id": "img-1", "skip_if_match": True}
    saved = current | {
        "zones": [location | {"resolved_disks": disks} for location, disks in locations],
        "disks": [boot_disks[1], data], "cpu_platform": "Auto", "cpu_auto": True,
    }
    scheduled_at = NOW + 3600
    plan = {
        "kind": "acquire", "name": "两区采购", "project_id": "p1", "channels": ["site"],
        "window_seconds": 600, "schedule": {"type": "once", "at": scheduled_at},
        "config": saved | {"max_price": "3", "purchase_limit": 1}, "template_id": "template-1", "template_version": 4,
    }
    with storage.connect(release_db) as conn:
        seed_directory(conn, [directory(FIRST), directory(SECOND, 120)])
        storage.set_settings(conn, {"collection_seconds": 120, "project_id": "p2"})
        conn.execute("INSERT INTO templates VALUES ('template-1','p1','采购模板',?,4)", (json.dumps(saved),))
        conn.execute("""INSERT INTO tasks(id,project_id,status,version,definition,next_at,created_at,updated_at)
                        VALUES ('task-1','p1','active',7,?,?,?,?)""", (json.dumps(plan), scheduled_at, NOW, NOW))
        conn.execute("INSERT INTO refresh_requests VALUES ('instances','p1',?)", (NOW - 25,))
        existing = refresh.submit(conn, "storage", "p2", ["p2"])
        conn.execute("INSERT INTO refresh_requests VALUES ('storage','p2',?)", (NOW - 20,))

    candidate = convert(release_db, tmp_path)
    task = TaskStore(candidate).get_task("task-1")
    assert task["version"] == 7 and task["template_version"] == 4
    assert task["status"] == "active" and task["next_at"] == scheduled_at
    assert task["config"] == current | {"max_price": "3", "purchase_limit": 1}
    with storage.connect(candidate) as conn:
        storage.require_current_schema(conn)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
        assert storage.get_settings(conn)["collection_seconds"] == 120
        assert storage.get_settings(conn)["project_id"] == "p2"
        assert json.loads(conn.execute("SELECT config FROM templates WHERE id='template-1'").fetchone()[0]) == current
        assert set(refresh.pending(conn)) == {("instances", "p1"), ("storage", "p2")}
        assert refresh.get(conn, existing)["project_id"] == "p2"
        counts = conn.execute("SELECT kind,project_id,COUNT(*) FROM refresh_batches GROUP BY kind,project_id").fetchall()
        assert [tuple(row) for row in counts] == [("instances", "p1", 1), ("storage", "p2", 1)]
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='refresh_requests'").fetchone()


def test_cutover_detects_inflight_work_and_runtime_rule_due_before_resume(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    started_at = NOW - 300
    instance = FIRST | {"id": "instance-1", "project_id": "p1", "state": "Running", "start_time": started_at}
    with storage.connect(release_db) as conn:
        conn.execute("INSERT INTO snapshots VALUES ('instances','p1',?,?,NULL)", (json.dumps([instance]), NOW))
        for project, rule in (("p1", "current"), ("p2", "other")):
            conn.execute("""INSERT INTO automation_rules VALUES
                (?,?,'instance-1',?,?,'满时关机','runtime_stop',?,'["site"]','active',1,?,?,?,?,0,'{}','{}')""",
                (rule, project, FIRST["region"], FIRST["zone"], json.dumps({"duration_minutes": 10}),
                 started_at, started_at, started_at, started_at))
        inflight = insert_run(conn, {"kind": "inspection", "name": "巡检", "project_id": "p1", "config": {},
                                     "window_seconds": 600}, NOW - 20, NOW - 20)
        storage.emit(conn, "unconfirmed-notice", {"project_id": "p1"}, ["feishu"])
    backup = tmp_path / "online.sqlite3"
    maintenance.backup(release_db, backup)
    report = migration.migrate(backup, hold_seconds=300)
    assert {(row["kind"], str(row["id"])) for row in report["blockers"]} == {
        ("rule", "current"), ("run", inflight["id"]), ("notification", "1"),
    }

    with storage.connect(release_db) as conn:
        conn.execute("UPDATE notifications SET state='delivered'")
        conn.execute("UPDATE task_runs SET state='succeeded'")
    candidate = convert(release_db, tmp_path)
    assert migration.resume_check(candidate)["ready"]
    assert migration.resume_check(candidate, hold_seconds=300)["blockers"][0]["id"] == "current"
    with storage.connect(candidate) as conn:
        conn.execute("UPDATE task_runs SET request_id=?", (f"automation:current:runtime:{started_at}",))
    assert migration.resume_check(candidate, hold_seconds=300)["ready"]


@pytest.mark.parametrize("resolved_in_zone", [True, False])
def test_migration_blocks_inconsistent_purchase_disk_evidence(release_db, tmp_path, monkeypatch, resolved_in_zone):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    system = {"purpose": "system", "type": "CLOUD_SSD", "size_gb": 80}
    data = {"purpose": "data", "type": "CLOUD_SSD", "size_gb": 50}
    worker_disks = [system, data]
    zone = FIRST | {"resolved_disks": worker_disks} if resolved_in_zone else FIRST
    scheduled_at = NOW + 3600
    plan = {
        "kind": "acquire", "name": "采购任务", "project_id": "p1", "channels": ["site"], "window_seconds": 600,
        "schedule": {"type": "once", "at": scheduled_at},
        "config": COMPUTE | {
            "zones": [zone], "image_id": "img-1", "max_price": "3", "cpu_auto": True, "cpu_platform": "Auto",
            "disks": worker_disks, "zone_storage": [FIRST | {"disks": [system, data | {"size_gb": 75}]}],
        },
    }
    with storage.connect(release_db) as conn:
        seed_directory(conn, [directory(FIRST)])
        conn.execute("""INSERT INTO tasks(id,project_id,status,version,definition,next_at,created_at,updated_at)
                        VALUES ('task-1','p1','active',1,?,?,?,?)""", (json.dumps(plan), scheduled_at, NOW, NOW))
    backup = tmp_path / "conflicting-backup.sqlite3"
    output = tmp_path / "candidate.sqlite3"
    maintenance.backup(release_db, backup)

    report = migration.migrate(backup, output)
    assert report["ready"] is False and not output.exists()
    [blocker] = report["blockers"]
    assert blocker["kind"] == "task" and blocker["id"] == "task-1"
    assert "磁盘或共享存储配置不一致" in blocker["reason"]


def test_migration_keeps_mcp_permissions_and_replays_committed_receipts(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    with storage.connect(release_db) as conn:
        reader = auth.issue(conn, name="读取", manage=False, ssh=False, days=None)
        operator = auth.issue(conn, name="操作", manage=True, ssh=False, days=1)
        revoked = auth.issue(conn, name="撤销", manage=True, ssh=True, days=None)
        auth.revoke(conn, revoked["key"]["id"])
    source_config = Config(release_db.parent, tmp_path / "secrets", tmp_path / "static", False, False)
    principal = auth.authenticate(release_db, operator["token"])
    request = {"project_id": "p1", "resource_id": "test-instance"}
    receipt = request | {"run_id": "sent-run", "state": "succeeded"}
    context = auth.current_principal.set(principal)
    try:
        assert common.mutate(source_config, "test-operation", "request-1", request, lambda _conn: receipt) == receipt
        common.issue_preview(source_config, "test-operation", request)
    finally:
        auth.current_principal.reset(context)

    candidate = convert(release_db, tmp_path)
    active = auth.authenticate(candidate, operator["token"])
    assert active == principal and active.manage and not active.ssh
    readonly = auth.authenticate(candidate, reader["token"])
    assert readonly is not None and not readonly.manage and not readonly.ssh
    assert auth.authenticate(candidate, revoked["token"]) is None
    with storage.connect(candidate) as conn:
        assert auth.get_key(conn, active.key_id)["expires_at"] == NOW + 86400
        assert not conn.execute("SELECT 1 FROM mcp_previews").fetchone()
    config = Config(candidate.parent, tmp_path / "secrets", tmp_path / "static", False, False)
    context = auth.current_principal.set(active)
    try:
        assert common.mutate(config, "test-operation", "request-1", request,
                             lambda _conn: pytest.fail("重复请求重新执行了操作")) == receipt
    finally:
        auth.current_principal.reset(context)


def test_migration_rebuilds_pool_and_capacity_rollups_with_project_scope(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    spec = COMPUTE | FIRST
    key = watches.catalog_spec_id(spec)
    scope = (spec["region"], spec["zone"], spec["gpu_model"], "uhost")
    pool = (spec["zone"], spec["gpu_model"], "exclusive")
    older, newer = NOW - 3600, NOW - 300
    with storage.connect(release_db) as conn:
        seed_directory(conn, [directory(FIRST)])
        for project, can_schedule in (("p1", True), ("p2", False)):
            conn.execute("INSERT INTO watches VALUES (?,?,?,?)", (f"watch-{project}", project, project, json.dumps(spec)))
            for when in (older, newer):
                record_capacity(conn, project, scope, {(1, 16, 64): can_schedule}, when)
        for stamp, cards in ((older, 4), (newer, 1)):
            availability.record_pool(conn, spec["region"], stamp, provider_updated_at=stamp, counts={pool: cards})
        conn.execute("INSERT INTO availability_pool_peaks VALUES (?,?,?,?,?,?)", (spec["region"], *pool, 12, NOW - 90000))
        item_id = conn.execute("SELECT id FROM availability_pool_items").fetchone()[0]
        conn.execute("INSERT INTO availability_hourly_counts VALUES ('pool',?,?,4,99)", (str(item_id), older))

    candidate = convert(release_db, tmp_path)
    with storage.connect(candidate) as conn:
        [reference] = availability_rollups.pool_references(conn, NOW, {})
        assert reference["reference"]["cards"] == 12
        hours = availability_rollups.pool_distribution(conn, spec["region"], *pool, older, NOW, hourly=True)
        assert [(row["start"], row["value"], row["count"]) for row in hours] == [(older, 1, 1), (older, 4, 1)]
        for project, count in (("p1", 2), ("p2", 0)):
            report = inventory.query(conn, source="watch", project_id=project, key=f"watch-{project}", now=NOW)
            [item] = report["items"]
            assert item["catalog_spec_id"] == key and item["binding_status"] == "bound"
            assert item["available"] is None and item["capacity_checked_at"] is None
            assert item["known_count"] == 2 and item["available_count"] == count
        with pytest.raises(KeyError):
            inventory.query(conn, source="watch", project_id="p2", key="watch-p1", now=NOW)


def test_migration_retains_billing_and_measured_usage_from_source_records(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    day = dashboard_usage._local_date(NOW)
    midnight = dashboard_usage._midnight(day)
    cycle = day.isoformat()[:7]
    start, end = NOW - 2400, NOW - 600
    resource = "test-uhost"
    with storage.connect(release_db) as conn:
        for n, project, cents, hours in ((1, "p1", 425, 1), (2, "p2", 9800, 2)):
            order = Order(str(n), project, "order-1", "OT_POSTPAID_PAYMENT", resource, "uhost", resource, "Post",
                          end, start, end, (cents, cents, 0, 0))
            billing.publish(conn, project, cycle, NOW - 300, NOW - 300, str(n), [project], [(order, "compute", resource)])
            conn.execute("INSERT INTO dashboard_usage_days VALUES (?,?,3600)", (project, midnight))
            conn.execute("INSERT INTO dashboard_usage_instance_days VALUES (?,?,?,?,?,?,?)",
                         (project, resource, midnight, resource, COMPUTE["gpu_model"], hours * 3600, hours * 1800))
            conn.execute(dashboard_cost.INSERT_INTERVAL, (
                project, resource, start, end, start, resource, COMPUTE["gpu_model"], 1, "Postpay", "7", 100.0,
                "[]", 1, 1, 0, 0,
            ))
        conn.execute("INSERT INTO dashboard_cost_daily VALUES ('p1',?,'fake',?,'wrong','4090','Postpay','{}')", (midnight, end))
        conn.execute("INSERT INTO dashboard_cost_manual_rates VALUES ('p1',?,?,1000)", (resource, start))
        expected = {project: billing.summary(conn, project, "today", "order_date", NOW, None) for project in ("p1", "p2")}

    candidate = convert(release_db, tmp_path)
    assert dashboard_cost_rollups.refresh(candidate, NOW) == 2
    with storage.connect(candidate) as conn:
        for project, amount, used in (("p1", "4.25", 1), ("p2", "98.00", 2)):
            actual = billing.summary(conn, project, "today", "order_date", NOW, None)
            assert actual == expected[project] and actual["totals"]["cash_cny"] == amount
            usage = dashboard_usage.summary(conn, project, "today", NOW)
            assert usage["gpu_hours"] == used and usage["average_utilization"] == 0.5
            estimates = dashboard_cost.summary(conn, project, "today", NOW, include_details=False)
            assert estimates["estimated_cost_cny"] == "3.5000"
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='dashboard_cost_manual_rates'").fetchone()
        assert not conn.execute("SELECT 1 FROM dashboard_cost_daily WHERE instance_id='fake'").fetchone()


def test_migration_rebuilds_terminal_and_gpu_boot_evidence_for_the_original_project(release_db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "now", lambda: NOW)
    old = FIRST | COMPUTE | {"id": "test-instance", "project_id": "p1", "name": "已释放", "create_time": NOW - 3600}
    active = old | {"project_id": "p2", "name": "当前实例", "state": "Stopped", "gpu": 0, "gpu_mode": "without_gpu",
                    "support_without_gpu_start": True, "gpu_boot_spec": {"gpu": 2, "cpu": 16, "memory_gb": 64}}
    with storage.connect(release_db) as conn:
        run = insert_run(conn, {
            "kind": "terminate", "name": "释放实例", "project_id": "p1", "window_seconds": 600,
            "config": {"instance_id": old["id"], "expected_instance": old},
        }, NOW - 300, NOW - 240, state="succeeded")
        conn.execute("UPDATE task_runs SET result=? WHERE id=?", (json.dumps({"disposition": "released"}), run["id"]))
        conn.executemany("INSERT INTO snapshots VALUES ('instances',?,?,?,NULL)", (
            ("p1", json.dumps([old]), NOW - 300), ("p2", json.dumps([active]), NOW - 120),
        ))

    candidate = convert(release_db, tmp_path)
    with storage.connect(candidate) as conn:
        released, _ = instance_reads.detail(conn, "p1", old["id"])
        assert released["archive_status"] == "released" and released["release_run_id"] == run["id"]
        assert instance_reads.active_snapshot(conn, "p1")["data"] == []
        loaded, _ = instance_reads.detail(conn, "p2", active["id"])
        assert loaded["name"] == "当前实例" and loaded["gpu"] == 0
        assert instance_assets.gpu_boot_target(conn, loaded)["gpu"] == 2
