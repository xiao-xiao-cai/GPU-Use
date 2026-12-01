"""Offline conversion of supported console backups to the current schema."""

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from gpu_console import storage
from gpu_console.application import purchase_options, task_config, watches
from gpu_console.application.idle_notices import SAMPLE_FRESHNESS
from gpu_console.storage import (
    catalog, dashboard_cost, dashboard_cost_rollups, dashboard_usage, instance_assets, instance_history, maintenance,
    public_keys, refresh,
)

SOURCE_VERSION = "v0.30.5"
# Names, declared types and primary-key positions from an initialized v0.30.5 database.
SOURCE_SCHEMA = "06d1d4d2e4a0a9672593c9265031ef48daf588b852b05d66982ee1e829dd9b98"
SCHEMA_V1 = "7eec859cf1232ce1f7ebdf6b70ff74c13faa513364f36635b3e29d8972e78ca5"
SUPPORTED_SOURCES = {0: (SOURCE_VERSION, SOURCE_SCHEMA), 1: ("v0.31.0–v0.32.0", SCHEMA_V1)}
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")

# Parent tables precede their dependents. Peak rows precede the samples that can extend them.
RETAINED_TABLES = (
    "administrators", "settings", "snapshots", "metrics", "instance_jupyter_overrides",
    "tasks", "templates", "task_runs", "task_audit", "task_operations", "task_run_warning_dismissals",
    "shutdown_owners", "external_shutdown_observations", "recovery_purchases", "recovery_log",
    "automation_rules", "instance_quotes", "instance_resize_quotes", "instance_history",
    "instance_gpu_boot_specs", "verified_boot_disks", "cardless_profiles",
    "watches", "catalog_watch_bindings", "availability_reminders", "availability_pool_items",
    "availability_pool_peaks", "availability_pool_samples", "capacity_profiles", "capacity_samples",
    "notifications", "notice_cadence", "idle_state", "idle_episodes", "idle_notice_resolutions",
    "idle_notification_runs", "idle_snoozes", "gpu_notice_states", "gpu_notice_episodes",
    "billing_projects", "billing_sync", "billing_orders", "dashboard_usage_days", "dashboard_usage_instance_days",
    "dashboard_usage_progress", "dashboard_cost_intervals", "dashboard_cardless_intervals",
    "dashboard_cost_progress", "dashboard_cost_history_imports",
    "storage_cost_samples", "storage_cost_daily", "storage_prices", "inventory_prices", "inventory_price_targets",
    "mcp_credentials", "mcp_receipts", "refresh_batches", "refresh_outcomes", "image_sources",
)
JSON_COLUMNS = {
    "settings": ("value",), "snapshots": ("data",), "tasks": ("definition",), "templates": ("config",),
    "task_runs": ("snapshot", "result"), "task_operations": ("data",), "task_audit": ("data",),
    "instance_quotes": ("config",), "instance_resize_quotes": ("expected", "target"), "instance_history": ("snapshot",),
    "watches": ("spec",), "automation_rules": ("config", "channels", "evidence", "progress"),
    "notifications": ("payload",), "mcp_receipts": ("result",), "capacity_profiles": ("members", "results", "scope"),
    "availability_reminders": ("channels",), "image_sources": ("scope",), "verified_boot_disks": ("disk",),
    "dashboard_cost_progress": ("instances",), "dashboard_usage_progress": ("instances",),
    "storage_cost_samples": ("resources",), "billing_projects": ("names",),
}


@contextmanager
def _open_backup(path: Path) -> Iterator[sqlite3.Connection]:
    path = path.resolve()
    if not path.is_file() or any(sidecar.exists() for sidecar in _sidecars(path)):
        raise ValueError("需要使用 gpu-admin backup 生成且已合并 SQLite 日志的独立文件")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema = OFF")
            yield conn
    except sqlite3.Error as error:
        raise ValueError(f"数据库未通过迁移校验（{type(error).__name__}）") from None


def _check_integrity(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("SQLite 完整性检查失败")
    violation = conn.execute("PRAGMA foreign_key_check").fetchone()
    if violation:
        raise ValueError(f"数据库外键检查失败（{violation[0]}）")


def _source_stamp(conn: sqlite3.Connection, now: int) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    tables = conn.execute("""SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'
                             AND name<>'gpu_backup_metadata' AND (?<>1 OR name<>'gpu_migration_install')
                             ORDER BY name""", (version,)).fetchall()
    schema = [(name, [tuple(row) for row in conn.execute(
        "SELECT name,type,pk FROM pragma_table_info(?) ORDER BY name", (name,),
    )]) for (name,) in tables]
    fingerprint = sha256(json.dumps(schema, separators=(",", ":")).encode()).hexdigest()
    if version not in SUPPORTED_SOURCES or fingerprint != SUPPORTED_SOURCES[version][1]:
        raise ValueError("此迁移入口需要受支持的 v0.30.5 或结构版本 1 的数据库备份")
    stamp = conn.execute("SELECT backup_at FROM gpu_backup_metadata LIMIT 2").fetchall()
    if len(stamp) != 1 or type(stamp[0][0]) is not int or not 0 < stamp[0][0] <= now:
        raise ValueError("需要使用 gpu-admin backup 生成且时间有效的备份")
    _check_integrity(conn)
    return stamp[0][0]


def _validate_json(conn: sqlite3.Connection) -> None:
    for table, columns in JSON_COLUMNS.items():
        invalid = " OR ".join(f"({column} IS NOT NULL AND NOT json_valid({column}))" for column in columns)
        if table in {"instance_quotes", "instance_resize_quotes"}:
            invalid = f"run_id IS NOT NULL AND ({invalid})"
        if conn.execute(f"SELECT 1 FROM {table} WHERE {invalid} LIMIT 1").fetchone():
            raise ValueError(f"数据库中的 {table} 包含无效 JSON")


def _object(value: str) -> dict:
    decoded = json.loads(value)
    if not isinstance(decoded, dict):
        raise ValueError("需要对象格式的数据")
    return decoded


def _encoded(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _purchase_config(config: dict, *, stock: bool = False) -> dict:
    zones = config.get("zones")
    if not isinstance(zones, list) or not all(isinstance(zone, dict) for zone in zones):
        raise ValueError("请选择当前可用区并重新预览")
    current = config | {"zones": [{key: zone.get(key) for key in ("region", "zone")} for zone in zones]}
    if stock:
        current["charge_type"] = "Spot" if config.get("charge_type") == "Spot" else "Postpay"
    current = task_config.validate_spec(current, pool_only=stock)
    if not stock:
        zone_storage = purchase_options.validate_zone_storage(
            current | {"zone_storage": config.get("zone_storage")}, resolved=True,
        )
        for zone, selected in zip(zones, zone_storage, strict=True):
            worker_disks = zone.get("resolved_disks", config.get("disks", []))
            actual_disks = task_config.validate_disks(worker_disks, data_only=False)
            actual_shared = zone.get("shared_storage", config.get("shared_storage"))
            if actual_disks != selected["disks"] or actual_shared != selected.get("shared_storage"):
                raise ValueError("各可用区的磁盘或共享存储配置不一致，请核对后重新保存")
        current["zone_storage"] = zone_storage
    return current


def _validate_live_spec(conn: sqlite3.Connection, config: dict, project: str, *, stock: bool) -> None:
    if not catalog.project_known(conn, project):
        raise ValueError("项目未出现在当前目录中，请同步项目并确认配置")
    for zone in config["zones"]:
        catalog.resolve_compute(conn, config | zone)
    if not stock:
        for spec in purchase_options.purchase_specs(config):
            purchase_options.verify_purchase_spec(conn, project, spec)


def _task_definition(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    definition = _object(row["definition"])
    config = definition.get("config")
    if not isinstance(config, dict) or definition.get("project_id") != row["project_id"]:
        raise ValueError("任务配置或项目归属有误")
    kind = definition.get("kind")
    if kind in {"acquire", "stock"}:
        stock = kind == "stock"
        if stock and config.get("stock_pool") is not True:
            raise ValueError("请按当前库存规格重新预览并确认")
        if not stock and config.get("cpu_platform") is not None and config.get("cpu_auto") is not True:
            raise ValueError("请用自动选配 CPU 重新预览并确认")
        current = _purchase_config(config, stock=stock)
        controls = ("email",) if stock else ("email", "shutdown_at", "max_price", "skip_if_match", "purchase_limit")
        definition["config"] = current | {key: config[key] for key in controls if key in config}
        _validate_live_spec(conn, current, row["project_id"], stock=stock)
    current = task_config.validate_task(definition)
    if template_id := definition.get("template_id"):
        if not conn.execute("SELECT 1 FROM templates WHERE project_id=? AND id=?", (row["project_id"], template_id)).fetchone():
            raise ValueError("无法核实引用的模板，请重新确认任务配置")
        current.update(
            template_id=template_id, template_version=task_config.integer(definition.get("template_version"), "模板版本"),
        )
    return current


def _template(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    config = _object(row["config"])
    if config.get("cpu_platform") is not None and config.get("cpu_auto") is not True:
        raise ValueError("请用自动选配 CPU 重新保存模板并确认引用任务")
    result = _purchase_config(config) | {"skip_if_match": task_config.optional_bool(config, "skip_if_match", True)}
    _validate_live_spec(conn, result, row["project_id"], stock=False)
    return result


def _watch(row: sqlite3.Row) -> dict:
    spec = _object(row["spec"])
    instance_type = spec.get("instance_type") or catalog.instance_type(spec.get("charge_type", "Postpay"))
    if instance_type not in catalog.POOL_BY_INSTANCE_TYPE:
        raise ValueError("所存规格的资源池有误，请核对关注项")
    stock = task_config.validate_spec(spec | {
        "zones": [{"region": spec.get("region"), "zone": spec.get("zone")}],
        "charge_type": "Spot" if instance_type == "spot" else "Postpay",
    }, pool_only=True)
    result = stock.pop("zones")[0] | stock | {"instance_type": instance_type}
    result["catalog_spec_id"] = catalog.compute_spec_id(result)
    if spec.get("catalog_spec_id") not in (None, result["catalog_spec_id"]):
        raise ValueError("所存规格与目录标识不一致，请重新绑定")
    return result


def _quote(row: sqlite3.Row) -> dict:
    config = _object(row["config"])
    result = _purchase_config(config) | {"skip_if_match": False, "purchase_limit": 1}
    quoted_disks = task_config.validate_disks(config.get("disks", []), data_only=False)
    storage_by_zone = result["zone_storage"]
    if (len(storage_by_zone) != 1 or quoted_disks != storage_by_zone[0]["disks"]
            or config["zones"][0].get("shared_storage") != storage_by_zone[0].get("shared_storage")):
        raise ValueError("已使用报价的存储配置不一致，请核对报价和运行记录")
    if config.get("cpu_platform"):
        result["cpu_platform"] = config["cpu_platform"]
    return result


def _due_tasks(conn: sqlite3.Connection, until: int) -> list[dict]:
    return [{"kind": "task", "id": row["id"], "next_at": row["next_at"],
             "reason": "任务会在此维护窗口进入执行范围，请核对计划"}
            for row in conn.execute("""SELECT id,next_at FROM tasks WHERE status='active' AND deleted_at IS NULL
                AND next_at<=?+CASE WHEN json_extract(definition,'$.kind')='shutdown' THEN ? ELSE 0 END ORDER BY next_at,id""",
                (until, task_config.SHUTDOWN_LEAD))]


def _due_rules(conn: sqlite3.Connection, now: int, until: int) -> list[dict]:
    rows = conn.execute("""WITH running AS (
        SELECT a.id,a.armed_at,a.skip_due_before,json_extract(i.value,'$.start_time') AS started_at,
               json_extract(i.value,'$.start_time') + json_extract(a.config,'$.duration_minutes') * 60 AS due_at
        FROM automation_rules a JOIN snapshots s ON s.kind='instances' AND s.scope=a.project_id
        JOIN json_each(s.data) i
        WHERE a.kind='runtime_stop' AND a.status='active'
          AND json_extract(i.value,'$.id')=a.instance_id AND json_extract(i.value,'$.project_id')=a.project_id
          AND json_extract(i.value,'$.region')=a.region AND json_extract(i.value,'$.zone')=a.zone
          AND json_extract(i.value,'$.state')='Running' AND json_type(i.value,'$.start_time')='integer'
          AND json_extract(i.value,'$.gpu_mode') IS NOT 'without_gpu'
    ) SELECT id,due_at FROM running WHERE started_at BETWEEN 1 AND :now
          AND due_at<=:until AND due_at>skip_due_before AND MAX(due_at,armed_at)>=:recent
          AND NOT EXISTS (SELECT 1 FROM task_runs r
                          WHERE r.request_id='automation:' || running.id || ':runtime:' || started_at)
      ORDER BY due_at,id""", {"now": now, "until": until, "recent": now - SAMPLE_FRESHNESS})
    return [{"kind": "rule", "id": row["id"], "next_at": row["due_at"],
             "reason": "运行时长上限将在维护窗口内生效，请核对停机规则"} for row in rows]


def _pending_blockers(conn: sqlite3.Connection, now: int, until: int) -> list[dict]:
    blockers = _due_tasks(conn, until) + _due_rules(conn, now, until)
    for (run_id,) in conn.execute("""SELECT id FROM task_runs WHERE
        (state IN ('queued','waiting','reconciling') AND (stopped=0 OR phase IS NOT NULL))
        OR (state='manual_review' AND phase IS NOT NULL) OR phase='review_shutdown'
        OR json_type(result,'$.shutdown_cleanup_pending')='true'
        OR json_type(result,'$.purchase_binding_conflict')='true' ORDER BY id"""):
        blockers.append({"kind": "run", "id": run_id, "reason": "请先结清在途操作或核对云端回执"})
    for (event_id,) in conn.execute("SELECT id FROM notifications WHERE channel<>'site' AND state='pending' ORDER BY id"):
        blockers.append({"kind": "notification", "id": event_id, "reason": "请先处理待投递的外部通知"})
    if storage.get_settings(conn)["restore_gate"]:
        blockers.append({"kind": "recovery", "reason": "请先完成备份恢复核对"})
    return blockers


def _review(source: sqlite3.Connection, now: int, until: int) -> tuple[dict, dict[str, dict[str, str]]]:
    backup_at = _source_stamp(source, now)
    _validate_json(source)
    blockers = _pending_blockers(source, now, until)
    conversions: dict[str, dict[str, str]] = {}
    if source.execute("PRAGMA user_version").fetchone()[0] == 1:
        return {"source_version": SUPPORTED_SOURCES[1][0], "backup_at": backup_at, "window_until": until,
                "ready": not blockers, "blockers": blockers}, conversions
    work = (
        ("templates", "template", "SELECT * FROM templates ORDER BY id", lambda row: _template(source, row)),
        ("tasks", "task", """SELECT * FROM tasks WHERE status<>'canceled'
                            OR (deleted_at IS NOT NULL AND status_before_delete IN ('active','paused','completed')) ORDER BY id""",
         lambda row: _task_definition(source, row)),
        ("watches", "watch", "SELECT * FROM watches ORDER BY id", _watch),
        ("instance_quotes", "quote", "SELECT * FROM instance_quotes WHERE run_id IS NOT NULL ORDER BY id", _quote),
    )
    for table, kind, query, convert in work:
        converted = conversions[table] = {}
        for row in source.execute(query):
            try:
                converted[row["id"]] = _encoded(convert(row))
            except (ValueError, KeyError, TypeError) as error:
                detail = str(error) if isinstance(error, ValueError) else "请核对记录所需的字段"
                blockers.append({"kind": kind, "id": row["id"], "reason": detail})
    for row in source.execute("SELECT b.*,w.project_id AS owner FROM catalog_watch_bindings b JOIN watches w ON w.id=b.watch_id"):
        converted = conversions["watches"].get(row["watch_id"])
        if row["project_id"] != row["owner"] or (converted and _object(converted)["catalog_spec_id"] != row["catalog_spec_id"]):
            blockers.append({"kind": "watch", "id": row["watch_id"], "reason": "请核对关注的项目及规格绑定"})
    for (row_id,) in source.execute("SELECT id FROM mcp_credentials WHERE key_id IS NULL OR manage NOT IN (0,1) OR ssh NOT IN (0,1)"):
        blockers.append({"kind": "mcp_key", "id": row_id, "reason": "请核对 Key 标识和权限"})
    return {"source_version": SOURCE_VERSION, "backup_at": backup_at, "window_until": until,
            "ready": not blockers, "blockers": blockers}, conversions


def _copy_tables(source: sqlite3.Connection, target: sqlite3.Connection, conversions: dict[str, dict[str, str]]) -> dict:
    fields = {"tasks": "definition", "templates": "config", "watches": "spec", "instance_quotes": "config"}
    counts = {}
    for table in RETAINED_TABLES:
        columns = [row[0] for row in target.execute("SELECT name FROM pragma_table_info(?) ORDER BY cid", (table,))]
        names = ",".join(f'"{name}"' for name in columns)
        marks = ",".join("?" for _ in columns)
        command = f"INSERT INTO {table}({names}) VALUES ({marks})"
        where = "WHERE run_id IS NOT NULL" if table in {"instance_quotes", "instance_resize_quotes"} else ""
        rows = source.execute(f"SELECT {names} FROM {table} {where} ORDER BY rowid")
        added = 0
        converted = conversions.get(table)
        while batch := rows.fetchmany(1000):
            values = [tuple(row) for row in batch]
            if converted is not None:
                key_col, json_col = columns.index("id"), columns.index(fields[table])
                values = [row[:json_col] + (converted.get(row[key_col], row[json_col]),) + row[json_col + 1:] for row in values]
            added += target.executemany(command, values).rowcount
        counts[table] = added
    return counts


def _copy_refreshes(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    scopes = refresh.pending(target)
    for kind, scope, requested_at in source.execute("SELECT kind,scope,requested_at FROM refresh_requests ORDER BY requested_at"):
        if (kind, scope) in scopes:
            continue
        if kind in {"instances", "storage"}:
            project = scope
        elif kind == "cfs":
            project, _, _ = json.loads(scope)
        elif kind == "stock":
            watch = target.execute("SELECT project_id FROM watches WHERE id=?", (scope,)).fetchone()
            if watch is None:
                continue
            project = watch[0]
        elif kind in {"pool", "catalog", "projects"}:
            project = None
        else:
            raise ValueError("无法识别待迁移的刷新类型")
        batch = refresh.submit(target, kind, project, [scope])
        target.execute("UPDATE refresh_batches SET requested_at=? WHERE id=?", (requested_at, batch))


def _retain_idle_latches(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    settings = storage.get_settings(target)
    rows = source.execute("""SELECT s.project_id,s.instance_id,s.started_at,s.first_idle_at
        FROM idle_state s LEFT JOIN idle_episodes e USING(project_id,instance_id)
        WHERE e.project_id IS NULL AND s.notified=1 AND s.first_idle_at BETWEEN s.started_at AND s.last_sample_at""")
    target.executemany("INSERT INTO idle_episodes VALUES (?,?,?,?,?,?)", (
        (*row, settings["idle_threshold"], settings["idle_warmup_minutes"]) for row in rows
    ))


def _normalize_task_config_issues(conn: sqlite3.Connection) -> None:
    conn.execute("""UPDATE task_runs AS r SET result=json_set(result,'$.task_config_issue',json('true'))
        WHERE r.state='manual_review' AND r.phase IS NULL AND r.task_id IS NOT NULL
        AND json_type(r.result)='object' AND json_type(r.result,'$.task_config_issue') IS NOT 'true'
        AND (json_extract(r.result,'$.task_config_issue')=1 OR (
            json_type(r.snapshot,'$.template_id')='text'
            AND json_extract(r.snapshot,'$.kind') IN ('stock','acquire')
            AND NOT EXISTS (SELECT 1 FROM task_operations WHERE run_id=r.id)
        ))""")


def _normalize_stock_results(conn: sqlite3.Connection) -> None:
    rows = conn.execute("""SELECT id,project_id,snapshot,result FROM task_runs
        WHERE state='succeeded' AND json_extract(snapshot,'$.kind')='stock'
        AND json_type(snapshot,'$.config')='object' AND json_type(result)='object'
        AND json_extract(result,'$.catalog_spec_id') IS NULL""")
    updates = []
    for row in rows:
        snapshot = _object(row["snapshot"])
        if snapshot.get("project_id") != row["project_id"]:
            continue
        config = snapshot["config"]
        result = _object(row["result"])
        reported = result.get("spec", {})
        if not isinstance(reported, dict) or reported.get("project_id", row["project_id"]) != row["project_id"]:
            continue
        if reported and any(reported.get(field) != config.get(field) for field in task_config.COMPUTE_FIELDS):
            continue
        region = result.get("region", reported.get("region"))
        zone = result.get("zone", reported.get("zone"))
        if not zone or reported.get("region", region) != region or reported.get("zone", zone) != zone:
            continue
        configured, charge = config.get("zones"), config.get("charge_type")
        if not isinstance(configured, list) or not isinstance(charge, str) or charge not in task_config.CHARGES:
            continue
        locations = [{"region": item.get("region"), "zone": zone} for item in configured if isinstance(item, dict)
                     and item.get("zone") == zone and (region is None or item.get("region") == region)]
        if len(locations) != 1:
            continue
        try:
            compute = task_config.validate_spec(config | {
                "zones": locations, "charge_type": "Spot" if charge == "Spot" else "Postpay",
            }, pool_only=True)
        except ValueError:
            continue
        spec = compute.pop("zones")[0] | compute
        target = {field: spec[field] for field in ("region", "zone")}
        updates.append((
            _encoded(result | target | {"catalog_spec_id": watches.catalog_spec_id(spec)}), row["id"],
        ))
    conn.executemany("UPDATE task_runs SET result=? WHERE id=?", updates)


def _restore_instance_evidence(conn: sqlite3.Connection) -> None:
    for row in conn.execute("SELECT scope,data FROM snapshots WHERE kind='instances' AND success_at IS NOT NULL").fetchall():
        project = row["scope"]
        saved = {item[0] for item in conn.execute("SELECT instance_id FROM instance_gpu_boot_specs WHERE project_id=?", (project,))}
        missing = []
        for instance in json.loads(row["data"]):
            if instance.get("id") in saved:
                continue
            if isinstance(instance.get("gpu_boot_spec"), dict) and instance.get("gpu") in (0, None):
                spec = instance["gpu_boot_spec"]
                instance = instance | {key: spec.get(key) for key in ("gpu", "cpu", "memory_gb", "cpu_platform")} | {
                    "gpu_mode": "with_gpu",
                }
            missing.append(instance)
        instance_assets.record_gpu_boot_specs(conn, project, missing)
    for row in conn.execute("""SELECT id,project_id,snapshot,result,updated_at FROM task_runs
        WHERE state='succeeded' AND json_extract(snapshot,'$.kind')='terminate'
        AND json_extract(result,'$.disposition')='released' ORDER BY updated_at""").fetchall():
        config = _object(row["snapshot"])["config"]
        instance_id = config.get("instance_id")
        if instance_id and not instance_history.released(conn, row["project_id"], instance_id):
            result = _object(row["result"])
            instance = config.get("expected_instance", {}) | {"id": instance_id, "project_id": row["project_id"]}
            if result.get("gpu_model"):
                instance["gpu_model"] = result["gpu_model"]
            observed_at = result.get("instance_review", {}).get("checked_at") or row["updated_at"]
            instance_history.save(conn, instance, "released", observed_at, row["id"])


def _prepare(
    source: sqlite3.Connection, path: Path, conversions: dict[str, dict[str, str]], now: int,
    *, backup_digest: str | None = None,
) -> dict:
    if source.execute("PRAGMA user_version").fetchone()[0] == 1:
        return _prepare_v1(source, path, backup_digest)
    storage.initialize(path)
    with storage.connect(path) as target:
        with storage.transaction(target):
            target.execute("DELETE FROM settings")
            counts = _copy_tables(source, target, conversions)
            _normalize_task_config_issues(target)
            _normalize_stock_results(target)
            _copy_refreshes(source, target)
            _retain_idle_latches(source, target)
            _restore_instance_evidence(target)
            watches.sync_bindings(target)
            target.execute("UPDATE capacity_profiles SET checked_at=NULL,next_at=?", (now,))
            target.execute("INSERT OR IGNORE INTO settings(name,value) VALUES ('feishu_policy_since',?)", (str(now),))
            dashboard_usage.restore_boundary(target, now)
            dashboard_cost.restore_boundary(target, now)
            dashboard_cost_rollups.reset(target)
            if backup_digest is not None:
                target.execute("CREATE TABLE gpu_migration_install (backup_digest TEXT PRIMARY KEY)")
                target.execute("INSERT INTO gpu_migration_install VALUES (?)", (backup_digest,))
            _check_integrity(target)
        _checkpoint(target)
    return counts


def _prepare_v1(source: sqlite3.Connection, path: Path, backup_digest: str | None) -> dict:
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with storage.connect(path) as target:
        source.backup(target)
        with storage.transaction(target):
            target.execute("DROP TABLE gpu_backup_metadata")
            target.execute("DROP TABLE IF EXISTS gpu_migration_install")
            target.execute("DELETE FROM sessions")
            target.execute("DELETE FROM login_attempts")
            target.execute("DELETE FROM system_status WHERE component IN ('worker','cloud')")
            public_keys.initialize(target)
            dashboard_usage.initialize_archive(target)
            target.execute(f"PRAGMA user_version = {storage.SCHEMA_VERSION}")
            if backup_digest is not None:
                target.execute("CREATE TABLE gpu_migration_install (backup_digest TEXT PRIMARY KEY)")
                target.execute("INSERT INTO gpu_migration_install VALUES (?)", (backup_digest,))
            _check_integrity(target)
        _checkpoint(target)
    return {"billing_orders": source.execute("SELECT COUNT(*) FROM billing_orders").fetchone()[0],
            "dashboard_usage_instance_days": source.execute("SELECT COUNT(*) FROM dashboard_usage_instance_days").fetchone()[0]}


def _checkpoint(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
        raise ValueError("SQLite 日志仍在使用，请停止服务并重试")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sidecars(path: Path) -> list[Path]:
    return [path.with_name(path.name + suffix) for suffix in SQLITE_SIDECARS]


def check_output_path(db: Path, output: Path) -> None:
    if output.resolve() in (db.resolve(), *_sidecars(db.resolve())):
        raise ValueError("输出路径不能使用服务的数据库或日志路径")
    if any(path.exists() or path.is_symlink() for path in (output, *_sidecars(output))):
        raise ValueError("输出路径及其 SQLite 日志路径须未占用")


def migrate(source: Path, output: Path | None = None, *, hold_seconds: int = 0) -> dict:
    """Check a closed backup, and optionally publish a new, verified candidate."""
    if output is not None:
        check_output_path(source, output)
    now = storage.now()
    with _open_backup(source) as conn:
        report, conversions = _review(conn, now, now + hold_seconds)
        if output is None or not report["ready"]:
            return report
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with TemporaryDirectory(dir=output.parent) as temp:
            prepared = Path(temp) / "candidate.sqlite3"
            report["rows_copied"] = _prepare(conn, prepared, conversions, now)
            os.link(prepared, output)
            _sync_directory(output.parent)
    return report


def _replace_stopped(db: Path, prepared: Path) -> None:
    # A read-only SQLite backup connection can leave empty WAL/SHM files behind.
    with storage.connect(db) as conn:
        _checkpoint(conn)
    if any(sidecar.exists() for sidecar in _sidecars(db)):
        raise ValueError("SQLite 日志仍在使用，请停止服务并重试")
    os.replace(prepared, db)
    _sync_directory(db.parent)


def _fingerprint(path: Path) -> str:
    with path.open("rb") as reader:
        return file_digest(reader, "sha256").hexdigest()


def install(db: Path, backup: Path, *, hold_seconds: int = 0) -> dict:
    """Take the final backup and replace the stopped database under one maintenance lock."""
    with maintenance.process_lock(db.parent, ".maintenance.lock"):
        if not db.is_file() or db.is_symlink():
            raise ValueError("找不到等待切换的数据库")
        check_output_path(db, backup)
        with storage.connect(db) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] not in SUPPORTED_SOURCES:
                raise ValueError("当前数据库不在待迁移结构")
            _checkpoint(conn)
        maintenance.backup_locked(db, backup)
        _sync_directory(backup.parent)
        with _open_backup(backup) as source, TemporaryDirectory(dir=db.parent) as temp:
            now = storage.now()
            report, conversions = _review(source, now, now + hold_seconds)
            if not report["ready"]:
                return report
            candidate = Path(temp) / "candidate.sqlite3"
            report["rows_copied"] = _prepare(source, candidate, conversions, now, backup_digest=_fingerprint(backup))
            now = storage.now()
            until = now + hold_seconds
            report["window_until"] = until
            report["blockers"] = _due_tasks(source, until) + _due_rules(source, now, until)
            report["ready"] = not report["blockers"]
            if report["ready"]:
                _replace_stopped(db, candidate)
            return report


def resume_check(db: Path, *, hold_seconds: int = 0) -> dict:
    """Read the schedule beside the serving Web/MCP processes before starting the worker."""
    with maintenance.process_lock(db.parent, ".maintenance.lock", shared=True):
        if not db.is_file():
            raise ValueError("找不到等待验收的数据库")
        now = storage.now()
        until = now + hold_seconds
        with storage.connect(db) as conn, storage.transaction(conn, immediate=False):
            storage.require_current_schema(conn)
            blockers = _pending_blockers(conn, now, until)
    return {"window_until": until, "ready": not blockers, "blockers": blockers}


def rollback(db: Path, backup: Path) -> dict:
    """Put the paired pre-cutover database back while readback still has the worker stopped."""
    with maintenance.process_lock(db.parent, ".maintenance.lock"):
        if not db.is_file() or db.is_symlink():
            raise ValueError("找不到等待回退的数据库")
        with storage.connect(db) as conn:
            storage.require_current_schema(conn)
            recorded = conn.execute("SELECT 1 FROM sqlite_schema WHERE name='gpu_migration_install'").fetchone()
            digest = conn.execute("SELECT backup_digest FROM gpu_migration_install").fetchone() if recorded else None
            if not digest or not backup.is_file() or digest[0] != _fingerprint(backup):
                raise ValueError("请使用本次切换保存的切换前备份")
            if conn.execute("SELECT 1 FROM system_status WHERE component IN ('worker','cloud')").fetchone():
                raise ValueError("后台已启动，请先核对切换后的操作和账单")
            _checkpoint(conn)
        with _open_backup(backup) as source, TemporaryDirectory(dir=db.parent) as temp:
            backup_at = _source_stamp(source, storage.now())
            source_version = SUPPORTED_SOURCES[source.execute("PRAGMA user_version").fetchone()[0]][0]
            prepared = Path(temp) / "rollback.sqlite3"
            os.close(os.open(prepared, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with storage.connect(prepared) as target:
                source.backup(target)
                target.execute("DROP TABLE gpu_backup_metadata")
                _check_integrity(target)
                _checkpoint(target)
            _replace_stopped(db, prepared)
    return {"source_version": source_version, "backup_at": backup_at, "ready": True, "blockers": []}
