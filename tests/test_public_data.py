"""Check the external read boundary, data coverage, retention and maintenance."""

import json
from datetime import datetime
from sqlite3 import OperationalError

import pytest
from fastapi.testclient import TestClient

from gpu_console import storage
from gpu_console.api import create_app
from gpu_console.api.auth import COOKIE, digest
from gpu_console.application.task_config import SHANGHAI
from gpu_console.config import Config
from gpu_console.domain.billing import Order, cycles
from gpu_console.mcp import auth as mcp_auth
from gpu_console.storage import billing, dashboard_usage, instance_history, maintenance, migration, public_keys

BASE = "/api/public/v1"
KEYS = "/api/public-keys"
DAY = int(datetime(2026, 12, 1, tzinfo=SHANGHAI).timestamp())
NOW = DAY + 12 * 3600
FIXTURE_SESSION = "synthetic-console-session"
CSRF = {"x-csrf-token": "synthetic-csrf"}


@pytest.fixture
def console(tmp_path, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(storage, "now", lambda: clock[0])
    config = Config(tmp_path / "data", tmp_path / "secrets", tmp_path / "static", False, False)
    with TestClient(create_app(config)) as web, TestClient(create_app(config)) as external:
        with storage.connect(config.db) as conn:
            conn.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(FIXTURE_SESSION), CSRF["x-csrf-token"], NOW + 60 * 86400))
        web.cookies.set(COOKIE, FIXTURE_SESSION)
        yield web, external, config.db, clock


def authorization(token):
    return {"Authorization": "Bearer " + token}


def issue(web, *, days=7):
    result = web.post(KEYS, headers=CSRF, json={"name": "Usage dashboard", "days": days})
    assert result.status_code == 201
    return result.json()


def test_credentials_are_independent_revocable_and_read_only(console):
    web, external, db, clock = console
    assert external.get(BASE + "/summary").status_code == 401
    assert web.get(BASE + "/summary").status_code == 401
    assert external.get(KEYS).status_code == 401
    assert web.post(KEYS, json={"name": "Denied"}).status_code == 403
    assert web.post(KEYS, headers=CSRF | {"Origin": "https://foreign.invalid"}, json={"name": "Denied"}).status_code == 403
    first = issue(web)
    original = authorization(first["token"])
    second = issue(web, days=None)
    persistent = authorization(second["token"])
    with storage.connect(db) as conn, storage.transaction(conn):
        mcp_key = mcp_auth.issue(conn, name="Only MCP", manage=False, ssh=False, days=None)["token"]
        assert first["token"] not in str([tuple(row) for row in conn.execute("SELECT * FROM public_api_keys")])
    assert mcp_auth.authenticate(db, first["token"]) is None
    assert external.get(BASE + "/summary", headers=authorization(mcp_key)).status_code == 401
    assert external.get(BASE + "/summary", params={"key": first["token"]}).status_code == 401
    assert external.get("/api/projects", headers=original).status_code == 401
    assert external.get(KEYS, headers=original).status_code == 401
    assert external.post("/api/instances/fake/start", headers=original).status_code in (401, 404, 405)
    assert external.post(BASE + "/summary", headers=original).status_code == 405
    result = external.get(BASE + "/summary", headers=original)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert result.json()["usage"]["gpu_hours"] is None
    assert result.json()["payments"]["cash_paid_cny"] is None
    assert external.get(BASE + "/summary", headers=original, params={"token": "extra"}).status_code == 422
    schema = external.get(BASE + "/openapi.json", headers=original).json()
    assert len(schema["paths"]) == 6
    assert all(path.startswith(BASE + "/") and set(methods) == {"get"} for path, methods in schema["paths"].items())
    assert schema["paths"][BASE + "/summary"]["get"]["security"] == [{"DataAPIKey": []}]
    metric_params = schema["paths"][BASE + "/instances/{instance_id}/metrics"]["get"]["parameters"]
    assert {param["name"] for param in metric_params} == {"instance_id", "project_id", "metric", "since", "until", "limit", "cursor"}
    assert "next_cursor" in schema["components"]["schemas"]["MetricPage"]["properties"]
    assert first["token"] not in web.get(KEYS).text and "token_hash" not in web.get(KEYS).text
    with storage.connect(db, read_only=True) as conn, pytest.raises(OperationalError, match="readonly"):
        conn.execute("DELETE FROM public_api_keys")
    path = KEYS + "/" + first["key"]["id"]
    rotated = web.post(path + "/rotate", headers=CSRF, json={"name": "Rotated", "days": 7}).json()
    assert external.get(BASE + "/summary", headers=original).status_code == 401
    assert external.get(BASE + "/summary", headers=authorization(rotated["token"])).status_code == 200
    clock[0] += 7 * 86400
    assert external.get(BASE + "/summary", headers=authorization(rotated["token"])).status_code == 401
    assert {key["id"]: key["status"] for key in web.get(KEYS).json()}[first["key"]["id"]] == "expired"
    assert web.delete(KEYS + "/" + second["key"]["id"], headers=CSRF).status_code == 204
    assert external.get(BASE + "/summary", headers=persistent).status_code == 401
    assert web.post(KEYS + "/" + second["key"]["id"] + "/rotate", headers=CSRF, json={"name": "Revoked"}).status_code == 422


def snapshot(conn, kind, scope, data, at=NOW, error=None):
    conn.execute("INSERT INTO snapshots VALUES (?,?,?,?,?)", (kind, scope, json.dumps(data), at, error))


def orders(conn, project, at, *entries):
    provider = "verified-" + project
    cycle = dashboard_usage._local_date(at).isoformat()[:7]
    receipts = [(
        Order(provider, project, f"fixture-order-{category}-{at}", "OT_POSTPAID_PAYMENT", instance, "uhost",
              "Internal order detail", "Postpay", at, at - 60, at, (cash, cash, 0, 0)), category, instance,
    ) for cash, category, instance in entries]
    billing.publish(conn, project, cycle, NOW, NOW, provider, [project], receipts)


def test_aggregates_from_the_ledger_and_returns_only_allowed_metadata(console):
    web, external, db, _ = console
    auth = authorization(issue(web)["token"])
    active = {"id": "train", "project_id": "a", "name": "训练机", "state": "Running", "gpu_model": "4090", "gpu": 2,
              "gpu_mode": "with_gpu", "start_time": DAY, "ip_addresses": [{"address": "192.0.2.15"}],
              "software_links": [{"url": "https://internal.invalid"}], "remark": "private-deploy-note"}
    stopped = {"id": "stopped", "project_id": "b", "name": "空闲", "state": "Stopped", "gpu": 1}
    with storage.connect(db) as conn, storage.transaction(conn):
        snapshot(conn, "projects", "", [{"id": "a", "name": "First"}, {"id": "b"}])
        snapshot(conn, "instances", "a", [active])
        snapshot(conn, "instances", "b", [stopped])
        snapshot(conn, "instances", "retired", [{**active, "id": "cached", "project_id": "retired"}], DAY - 10)
        snapshot(conn, "metrics", "a", [], NOW - 40, "raw collector error")
        instance_history.save(conn, {**active, "id": "gone"}, "released", DAY - 1)
        orders(conn, "a", DAY + 3600, (125, "compute", "train"), (30, "storage", None))
        orders(conn, "b", DAY + 7200, (0, "compute", "stopped"))
        orders(conn, "past", DAY - 60 * 86400, (-15, "compute", "past-instance"))
        for timestamp in (DAY + 60, DAY + 120):
            dashboard_usage.observe(conn, "a", [active], {"train": {timestamp: {"private-card-a": 0.0, "card-b": 60.0}}}, timestamp, 60)
            dashboard_usage.observe(conn, "b", [stopped], {}, timestamp, 60)
        conn.executemany("INSERT INTO metrics VALUES (?,?,?,?,?,?)", [
            ("a", "train", "cloudwatch_gpu_util", "private-card-a", NOW - 10, 0.0),
            ("a", "train", "cloudwatch_gpu_memory_usage", "private-card-a", NOW - 10, 37.0),
            ("a", "train", "cloudwatch_gpu_util", "private-card-a", NOW - 20, 72.0),
            ("a", "train", "cloudwatch_sys_disk_used_per", "secret-mount", NOW - 10, 50.0),
            ("a", "train", "cloudwatch_gpu_util", "private-card-a", NOW - 31 * 86400, 88.0),
            ("b", "stopped", "cloudwatch_gpu_util", "other-project", NOW - 10, 98.0),
        ])
        conn.execute("INSERT INTO dashboard_cardless_intervals VALUES (?,?,?,?,?,?)",
                     ("b", "stopped", DAY + 60, DAY + 120, "6.0", "account"))
        storage.set_settings(conn, {"retention_days": 2})

    def read(path, **query):
        result = external.get(BASE + path, headers=auth, params=query)
        assert result.status_code == 200, result.text
        for private in ("192.0.2.15", "internal.invalid", "private-deploy-note", "raw collector error",
                        "secret-mount", "private-card-a", "fixture-order", "Internal order detail"):
            assert private not in result.text
        return result.json()

    account = read("/summary")
    assert account["payments"]["cash_paid_cny"] == "1.40"
    assert account["payments"]["cash_paid_by_category_cny"]["compute"] == "1.10"
    assert account["payments"]["status"] == "partial"
    assert account["today_estimate"]["compute_cny"] == "0.1000"
    assert account["usage"]["gpu_hours"] == pytest.approx(2 / 60)
    assert account["usage"]["average_gpu_utilization"] == 30
    assert read("/summary", project_id="a", instance_id="train")["payments"]["cash_paid_cny"] == "1.25"
    assert read("/summary", project_id="b", instance_id="stopped")["usage"]["gpu_hours"] == 0
    assert read("/summary", project_id="a", instance_id="gone")["usage"]["gpu_hours"] is None
    today = read("/daily", range="today")["days"][0]
    assert today["date"] == "2026-12-01" and today["payments"]["cash_paid_cny"] == "1.55"
    assert len(read("/daily")["days"]) == 30
    assert read("/projects", limit=1)["next_offset"] == 1
    assert [row["project_id"] for row in read("/projects", offset=2)["items"] if not row["current"]] == ["past", "retired"]
    assert [row["instance_id"] for row in read("/instances")["items"]] == ["train", "stopped"]
    assert [row["instance_id"] for row in read("/instances", view="archived")["items"]] == ["gone", "past-instance", "cached"]
    assert read("/instances/gone", project_id="a")["instance"]["state"] == "Released"
    assert read("/instances/train", project_id="a")["instance"]["gpu_count"] == 2
    retired = read("/instances/cached", project_id="retired")
    assert not retired["instance"]["current"] and retired["status"] == "partial"
    assert external.get(BASE + "/instances/train", headers=auth, params={"project_id": "b"}).status_code == 404
    assert external.get(BASE + "/summary", headers=auth, params={"instance_id": "train"}).status_code == 422
    assert external.get(BASE + "/instances/train/metrics", headers=auth,
                        params={"project_id": "a", "since": NOW - 31 * 86400}).status_code == 422
    first = read("/instances/train/metrics", project_id="a", metric="gpu_utilization", limit=1, since=NOW - 3 * 86400)
    assert first["status"] == "partial" and first["since"] == NOW - 2 * 86400
    assert first["last_sample_at"] == NOW - 10 and first["next_cursor"]
    assert first["items"][0]["value"] == 0
    second = read("/instances/train/metrics", project_id="a", metric="gpu_utilization", cursor=first["next_cursor"])
    assert second["items"][0]["series_id"] == first["items"][0]["series_id"]
    assert second["items"][0]["value"] == 72 and second["next_cursor"] is None
    assert len(read("/instances/train/metrics", project_id="a")["items"]) == 3
    assert read("/instances/train/metrics", project_id="a", since=NOW - 5 * 86400, until=NOW - 3 * 86400)["items"] == []


def test_billing_only_confirms_zero_after_all_required_snapshots_are_fresh(console):
    web, external, db, clock = console
    headers = authorization(issue(web)["token"])
    window_start, window_end = billing.SYNC_WINDOW
    yesterday_sync = DAY + window_start
    next_midnight = DAY + 86400
    clock[0] = next_midnight + window_end - 1
    history = cycles(dashboard_usage._local_date(clock[0]))
    with storage.connect(db) as conn, storage.transaction(conn):
        snapshot(conn, "projects", "", [{"id": "a"}, {"id": "b"}])
        conn.executemany("INSERT INTO billing_sync VALUES (?,?,?,?,NULL)", [
            (pid, cycle, yesterday_sync, yesterday_sync) for pid in ("a", "b") for cycle in history
            if (pid, cycle) != ("b", history[0])
        ])

    def read(path, **params):
        return external.get(BASE + path, params=params, headers=headers).json()

    incomplete = read("/summary")["payments"]
    assert incomplete["status"] == "partial" and incomplete["missing_project_cycles"] == 1
    assert incomplete["cash_paid_cny"] is None
    assert all(value is None for value in incomplete["cash_paid_by_category_cny"].values())
    assert read("/daily", range="today")["days"][0]["payments"]["cash_paid_cny"] is None
    with storage.connect(db) as conn, storage.transaction(conn):
        billing.publish(conn, "b", history[0], yesterday_sync, yesterday_sync, None, [], [])
    before_close = read("/summary")["payments"]
    assert before_close["status"] == "ready" and before_close["cash_paid_cny"] == "0.00"

    clock[0] += 1
    stale = read("/summary")["payments"]
    assert stale["status"] == "partial" and stale["missing_project_cycles"] == 4
    assert stale["cash_paid_cny"] is None and stale["last_synced_at"] == yesterday_sync
    charges = (175, 175, 0, 0)
    order = Order("verified-a", "a", "fixture-paid", "OT_POSTPAID_PAYMENT", "gpu", "uhost", None, "Postpay",
                  next_midnight + 30, None, None, charges)
    synced_at = next_midnight + window_start
    with storage.connect(db) as conn, storage.transaction(conn):
        billing.publish(conn, "a", history[0], synced_at, synced_at, "verified-a", ["a"], [(order, "compute", "gpu")])
    partly_recovered = read("/summary")["payments"]
    assert partly_recovered["status"] == "partial" and partly_recovered["cash_paid_cny"] == "1.75"
    assert partly_recovered["cash_paid_by_category_cny"]["compute"] == "1.75"
    assert partly_recovered["cash_paid_by_category_cny"]["storage"] is None
    with storage.connect(db) as conn, storage.transaction(conn):
        billing.publish(conn, "a", history[1], synced_at, synced_at, "verified-a", ["a"], [])
        for cycle in history[:2]:
            billing.publish(conn, "b", cycle, synced_at, synced_at, None, [], [])
    recovered = read("/summary")["payments"]
    assert recovered["status"] == "ready" and recovered["missing_project_cycles"] == 0
    assert recovered["cash_paid_cny"] == "1.75" and recovered["cash_paid_by_category_cny"]["storage"] == "0.00"
    assert read("/daily", range="today")["days"][0]["payments"]["status"] == "ready"


def test_instance_usage_expected_seconds_stops_at_archival_and_clips_each_day(console):
    web, external, db, clock = console
    headers = authorization(issue(web)["token"])
    first, last = DAY - 60, DAY + 60
    archived = {"id": "closed", "project_id": "a", "state": "Stopped", "gpu": 2, "create_time": first}
    unknown = {"id": "uncertain", "project_id": "a", "state": "Stopped", "gpu": 1}
    current = {"id": "new", "project_id": "a", "state": "Stopped", "gpu": 1, "create_time": DAY + 600}
    with storage.connect(db) as conn, storage.transaction(conn):
        snapshot(conn, "projects", "", [{"id": "a"}])
        snapshot(conn, "instances", "a", [current])
        for at in (first, last):
            dashboard_usage.observe(conn, "a", [archived, unknown], {}, at, 60)
        for row in (archived, unknown):
            instance_history.save(conn, row, "released", last)

    def read(instance_id, path="/summary", **params):
        result = external.get(BASE + path, params={"project_id": "a", "instance_id": instance_id, **params}, headers=headers)
        assert result.status_code == 200
        return result.json()

    original = read("closed")["usage"]
    assert original["covered_seconds"] == original["expected_seconds"] == 120
    assert original["gpu_hours"] == 0 and original["status"] == "ready"
    clock[0] += 86400
    assert read("closed")["usage"] == original
    days = [day["usage"] for day in read("closed", "/daily", range="7d")["days"]]
    assert [day["expected_seconds"] for day in days[-3:]] == [60, 60, 0]
    assert [day["gpu_hours"] for day in days[-3:]] == [0, 0, None]
    assert read("uncertain")["usage"]["status"] == "partial"
    assert read("new")["usage"]["expected_seconds"] == clock[0] - current["create_time"]
    assert read("new")["usage"]["status"] == "pending"
    assert external.get(BASE + "/summary", params={"project_id": "a", "instance_id": "absent"}, headers=headers).status_code == 404


def test_metric_status_uses_requested_window_and_cursor_survives_late_samples(console):
    web, external, db, clock = console
    headers = authorization(issue(web)["token"])
    path = BASE + "/instances/train/metrics"
    selected_metric = "gpu_utilization"
    active = {"id": "train", "project_id": "a", "state": "Running", "gpu": 2}
    with storage.connect(db) as conn, storage.transaction(conn):
        snapshot(conn, "projects", "", [{"id": "a"}])
        snapshot(conn, "instances", "a", [active])
        snapshot(conn, "metrics", "a", [])
        storage.set_settings(conn, {"retention_days": 2})
        conn.executemany("INSERT INTO metrics VALUES ('a','train','cloudwatch_gpu_util',?,?,?)", [
            ("card-a", NOW - 10, 10), ("card-b", NOW - 10, 20), ("card-a", NOW - 40, 40),
        ])

    def read(**params):
        result = external.get(path, params={"project_id": "a", "metric": selected_metric, **params}, headers=headers)
        assert result.status_code == 200, result.text
        return result.json()

    empty = read(since=DAY, until=DAY + 120)
    assert empty["status"] == "pending" and not empty["items"] and empty["last_sample_at"] is None
    clipped = read(since=NOW - 3 * 86400)
    assert clipped["status"] == "partial" and clipped["since"] == NOW - 2 * 86400

    first = read(limit=1)
    assert first["status"] == "ready" and first["items"][0]["value"] == 20
    with storage.connect(db) as conn, storage.transaction(conn):
        conn.executemany("INSERT INTO metrics VALUES ('a','train','cloudwatch_gpu_util',?,?,?)", [
            ("card-a", NOW - 5, 5), ("card-c", NOW - 10, 30),
        ])
    clock[0] += 1
    second = read(limit=1, cursor=first["next_cursor"])
    third = read(limit=1, cursor=second["next_cursor"])
    assert [page["items"][0]["value"] for page in (first, second, third)] == [20, 10, 40]
    assert second["items"][0]["sampled_at"] == first["items"][0]["sampled_at"]
    assert second["items"][0]["series_id"] != first["items"][0]["series_id"]
    assert third["next_cursor"] is None and third["status"] == "ready"
    assert third["since"] == first["since"] and third["until"] == first["until"] == NOW
    assert third["last_sample_at"] == NOW - 5
    assert [item["value"] for item in read()["items"]] == [5, 30, 20, 10, 40]
    for params in ({"cursor": first["next_cursor"], "until": NOW - 1},
                   {"cursor": first["next_cursor"], "metric": "cpu_utilization"}, {"cursor": "invalid"}, {"offset": 1}):
        assert external.get(path, params={"project_id": "a", **params}, headers=headers).status_code == 422


def test_archive_keeps_cumulative_and_zero_evidence_atomically(console):
    web, external, db, clock = console
    headers = authorization(issue(web, days=None)["token"])
    row = {"id": "train", "project_id": "a", "state": "Running", "gpu_mode": "with_gpu", "start_time": DAY, "gpu": 2}
    stopped = {"id": "stopped", "project_id": "a", "state": "Stopped", "gpu": 1}
    with storage.connect(db) as conn, storage.transaction(conn):
        snapshot(conn, "projects", "", [{"id": "a"}])
        snapshot(conn, "instances", "a", [row, stopped])
        for now in (DAY + 60, DAY + 120):
            dashboard_usage.observe(conn, "a", [row, stopped], {"train": {now: {"GPU-1": 0, "GPU-2": 0}}}, now, 60)
    before = external.get(BASE + "/summary", headers=headers).json()["usage"]
    assert before["gpu_hours"] == pytest.approx(2 / 60)
    clock[0] += 31 * 86400
    with storage.connect(db) as conn:
        with pytest.raises(RuntimeError), storage.transaction(conn):
            dashboard_usage.trim(conn, clock[0])
            raise RuntimeError("fixture aborted transaction")
        assert conn.execute("SELECT COUNT(*) FROM dashboard_usage_archived_instances").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM dashboard_usage_instance_days").fetchone()[0] == 1
        dashboard_usage.trim(conn, clock[0])
    with storage.connect(db) as conn:
        dashboard_usage.trim(conn, clock[0])
        assert conn.execute("SELECT COUNT(*) FROM dashboard_usage_instance_days").fetchone()[0] == 0
        assert conn.execute("SELECT SUM(gpu_seconds) FROM dashboard_usage_archived_instances").fetchone()[0] == 120
    after = external.get(BASE + "/summary", headers=headers).json()["usage"]
    for field in ("gpu_hours", "average_gpu_utilization", "first_recorded_on", "last_recorded_on", "covered_seconds"):
        assert before[field] == after[field]
    stopped_usage = external.get(BASE + "/summary", headers=headers, params={"project_id": "a", "instance_id": "stopped"}).json()
    assert stopped_usage["usage"]["gpu_hours"] == 0
    assert all(day["usage"]["gpu_hours"] is None for day in external.get(BASE + "/daily", headers=headers).json()["days"])


def test_v1_cutover_preserves_original_records_and_restore_clears_data_keys(tmp_path, monkeypatch):
    db = tmp_path / "db" / "console.sqlite3"
    backup = tmp_path / "preflight.sqlite3"
    cutover = tmp_path / "before-cutover.sqlite3"
    recovery = tmp_path / "current.sqlite3"
    monkeypatch.setattr(storage, "now", lambda: NOW)
    storage.initialize(db)
    with storage.connect(db) as conn, storage.transaction(conn):
        for table in ("public_api_keys", "dashboard_usage_archived_projects", "dashboard_usage_archived_instances",
                      "dashboard_usage_instance_coverage", "dashboard_usage_archived_coverage"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("PRAGMA user_version = 1")
        conn.execute("CREATE TABLE gpu_migration_install (backup_digest TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO gpu_migration_install VALUES ('fixture-from-previous-cutover')")
        orders(conn, "a", DAY + 60, (12, "compute", "train"))
        conn.execute("INSERT INTO dashboard_usage_instance_days VALUES ('a','train',?,'GPU','4090',?,?)", (DAY, 120, 0.0))
        token = mcp_auth.issue(conn, name="Existing", manage=False, ssh=False, days=None)["token"]
    with pytest.raises(ValueError, match="数据库结构与当前服务不匹配"):
        storage.initialize(db)
    maintenance.backup(db, backup)
    assert migration.migrate(backup)["ready"]
    candidate = tmp_path / "candidate.sqlite3"
    assert migration.migrate(backup, candidate)["rows_copied"] == {"billing_orders": 1, "dashboard_usage_instance_days": 1}
    assert migration.install(db, cutover)["ready"]
    assert migration.resume_check(db)["ready"]
    storage.initialize(db)
    assert mcp_auth.authenticate(db, token) is not None
    with storage.connect(db) as conn, storage.transaction(conn):
        assert conn.execute("SELECT cash_cents FROM billing_orders").fetchone()[0] == 12
        assert conn.execute("SELECT gpu_seconds FROM dashboard_usage_instance_days").fetchone()[0] == 120
    assert migration.rollback(db, cutover)["source_version"] == "v0.31.0–v0.32.0"
    with storage.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("SELECT cash_cents FROM billing_orders").fetchone()[0] == 12
    assert migration.install(db, tmp_path / "new-cutover.sqlite3")["ready"]
    with storage.connect(db) as conn, storage.transaction(conn):
        external = public_keys.issue(conn, "External", None, NOW)
    maintenance.backup(db, recovery)
    maintenance.restore(db, recovery)
    with storage.connect(db, read_only=True) as conn:
        assert not public_keys.authenticate(conn, external["token"], NOW)
        assert conn.execute("SELECT gpu_seconds FROM dashboard_usage_instance_days").fetchone()[0] == 120
