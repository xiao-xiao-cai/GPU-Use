"""Account-wide read models backed by the console's recorded usage and billing."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from sqlite3 import Connection

from gpu_console import storage
from gpu_console.domain.billing import CATEGORIES, cycles
from gpu_console.storage import billing, dashboard_cost_estimate, instance_history
from gpu_console.storage.dashboard_usage import RETENTION_DAYS, _local_date, _midnight

METRICS = {
    "gpu_utilization": "cloudwatch_gpu_util",
    "gpu_memory_utilization": "cloudwatch_gpu_memory_usage",
    "cpu_utilization": "uhost_cpu_used",
    "memory_utilization": "cloudwatch_memory_usage",
}
_METRIC_NAMES = {value: key for key, value in METRICS.items()}
_INSTANCE_SOURCES = ("instance_history", "dashboard_usage_instance_days", "dashboard_usage_archived_instances",
                     "dashboard_usage_instance_coverage", "dashboard_usage_archived_coverage", "billing_orders")
_PROJECT_SOURCES = ("dashboard_usage_progress", "dashboard_usage_days", "dashboard_usage_archived_projects", "billing_sync", *_INSTANCE_SOURCES)


@dataclass(frozen=True)
class Scope:
    project_id: str | None
    instance_id: str | None

    def where(self, *, instances: bool = True) -> tuple[str, tuple[str, ...]]:
        filters, values = [], []
        if self.project_id is not None:
            filters.append("project_id=?")
            values.append(self.project_id)
        if instances and self.instance_id is not None:
            filters.append("instance_id=?")
            values.append(self.instance_id)
        return (" AND " + " AND ".join(filters) if filters else "", tuple(values))


def projects(conn: Connection) -> tuple[dict[str, dict], dict]:
    snapshot = storage.snapshot(conn, "projects")
    current = {row["id"]: {"project_id": row["id"], "name": row.get("name"), "current": True} for row in snapshot["data"]}
    historical = conn.execute(" UNION ".join([
        "SELECT scope FROM snapshots WHERE kind='instances' AND success_at IS NOT NULL",
        *(f"SELECT project_id FROM {table}" for table in _PROJECT_SOURCES),
    ]))
    return current | {pid: {"project_id": pid, "name": None, "current": False} for (pid,) in historical if pid not in current}, snapshot


def source_status(snapshot: dict, now: int, max_age: int) -> str:
    if snapshot["success_at"] is None:
        return "pending"
    return "partial" if snapshot["error"] or now - snapshot["success_at"] > max_age else "ready"


def _instance(row: dict, project_id: str, observed_at: int | None, current: bool) -> dict:
    return {
        "project_id": project_id, "instance_id": row["id"], "name": row.get("name"), "current": current,
        "state": row.get("state"), "gpu_model": row.get("gpu_model"), "gpu_count": row.get("gpu"),
        "gpu_mode": row.get("gpu_mode"), "observed_at": observed_at,
    }


def _active(row: dict, project_id: str) -> bool:
    return row.get("project_id", project_id) == project_id and row.get("state") not in instance_history.TERMINAL


def instances(conn: Connection, projects: dict[str, dict], archived: bool) -> tuple[list[dict], list[dict]]:
    items, snapshots = [], []
    for project_id, project in projects.items():
        if not archived and not project["current"]:
            continue
        snapshot = storage.snapshot(conn, "instances", project_id)
        if project["current"]:
            snapshots.append(snapshot)
        history = {row["id"]: row for row in instance_history.list_project(conn, project_id)}
        active = {row["id"]: row for row in snapshot["data"] if _active(row, project_id) and row["id"] not in history}
        if not archived:
            items.extend(_instance(row, project_id, snapshot["success_at"], True) for row in active.values())
            continue
        items.extend(_instance(row, project_id, row["archived_at"], False) for row in history.values())
        if not project["current"]:
            items.extend(_instance(row, project_id, snapshot["success_at"], False) for row in active.values())
        ids = conn.execute(" UNION ".join(
            f"SELECT instance_id FROM {table} WHERE project_id=? AND instance_id IS NOT NULL" for table in _INSTANCE_SOURCES
        ), (project_id,) * len(_INSTANCE_SOURCES))
        items.extend(_instance({"id": iid}, project_id, None, False) for (iid,) in ids if iid not in active and iid not in history)
    return sorted(items, key=lambda item: (item["project_id"], item["instance_id"])), snapshots


def instance(conn: Connection, project_id: str, instance_id: str) -> dict:
    if history := instance_history.get(conn, project_id, instance_id):
        return _instance(history, project_id, history["archived_at"], False)
    snapshot = storage.snapshot(conn, "instances", project_id)
    for row in snapshot["data"]:
        if row["id"] == instance_id and _active(row, project_id):
            current = any(item["id"] == project_id for item in storage.snapshot(conn, "projects")["data"])
            return _instance(row, project_id, snapshot["success_at"], current)
    exists = conn.execute("SELECT 1 FROM (" + " UNION ALL ".join(
        f"SELECT 1 FROM {table} WHERE project_id=? AND instance_id=?" for table in _INSTANCE_SOURCES
    ) + ") LIMIT 1", (project_id, instance_id) * len(_INSTANCE_SOURCES)).fetchone()
    if exists:
        return _instance({"id": instance_id}, project_id, None, False)
    raise KeyError("找不到该项目下的实例")


def _usage_evidence(conn: Connection, scope: Scope, start: int | None, end_day: int) -> dict:
    gpu_filter, gpu_args = scope.where()
    project_filter, project_args = scope.where(instances=False)
    bounds = " AND day>=? AND day<=?" if start is not None else " AND day<=?"
    days = (start, end_day) if start is not None else (end_day,)
    selects = [f"""SELECT project_id,day AS first_day,day AS last_day,0 AS covered,
                   gpu_seconds,utilization_gpu_seconds AS weighted
                   FROM dashboard_usage_instance_days WHERE 1=1{gpu_filter}{bounds}"""]
    args = gpu_args + days
    coverage_table = "dashboard_usage_days" if scope.instance_id is None else "dashboard_usage_instance_coverage"
    coverage_filter, coverage_args = (project_filter, project_args) if scope.instance_id is None else (gpu_filter, gpu_args)
    selects.append(f"""SELECT project_id,day,day,observed_seconds,0,0
                       FROM {coverage_table} WHERE 1=1{coverage_filter}{bounds}""")
    args += coverage_args + days
    if start is None:
        selects.append(f"""SELECT project_id,first_day,last_day,0,gpu_seconds,utilization_gpu_seconds
                           FROM dashboard_usage_archived_instances WHERE 1=1{gpu_filter}""")
        args += gpu_args
        archive = "dashboard_usage_archived_projects" if scope.instance_id is None else "dashboard_usage_archived_coverage"
        selects.append(f"""SELECT project_id,first_day,last_day,observed_seconds,0,0
                           FROM {archive} WHERE 1=1{coverage_filter}""")
        args += coverage_args
    group_by = "project_id,first_day" if start is not None else "project_id"
    rows = conn.execute(f"""SELECT project_id,MIN(first_day) AS first_day,MAX(last_day) AS last_day,
                           SUM(covered) AS covered,SUM(gpu_seconds) AS gpu_seconds,SUM(weighted) AS weighted
                           FROM ({' UNION ALL '.join(selects)}) GROUP BY {group_by}""", args)
    evidence = defaultdict(dict)
    for row in rows:
        evidence[row["first_day"] if start is not None else None][row["project_id"]] = row
    return evidence


def usage(conn: Connection, scope: Scope, selected: dict[str, dict], now: int, days: list[int]) -> dict:
    today = _midnight(_local_date(now))
    evidence = _usage_evidence(conn, scope, days[0] if days else None, today)
    progress = dict(conn.execute("SELECT project_id,first_at FROM dashboard_usage_progress"))
    result = {}
    for day in days or [None]:
        rows = evidence[day]
        occupied = sum(row["gpu_seconds"] for row in rows.values())
        weighted = sum(row["weighted"] for row in rows.values())
        covered = sum(row["covered"] for row in rows.values())
        expected = 0
        for pid, project in selected.items():
            row = rows.get(pid)
            if day is not None:
                first = day if project["current"] or row else None
            else:
                first = row["first_day"] if row else None
                if scope.instance_id is None and progress.get(pid) is not None:
                    first = progress[pid]
            if first is None:
                continue
            if day is not None or project["current"]:
                end = min(day + 86400, now) if day is not None else now
            else:
                end = min(row["last_day"] + 86400, now) if row else first
            expected += max(0, end - first)
        known = bool(occupied or covered)
        complete = expected and covered >= expected and all(pid in rows or not project["current"] for pid, project in selected.items())
        first_day = min((row["first_day"] for row in rows.values()), default=None)
        last_day = max((row["last_day"] for row in rows.values()), default=None)
        result[day] = {
            "gpu_hours": occupied / 3600 if known else None,
            "average_gpu_utilization": weighted / occupied if occupied else None,
            "first_recorded_on": _local_date(first_day).isoformat() if first_day is not None else None,
            "last_recorded_on": _local_date(last_day).isoformat() if last_day is not None else None,
            "covered_seconds": covered,
            "expected_seconds": expected,
            "status": "ready" if known and complete else "partial" if known else "pending",
        }
    return result


def _cash(cents: int | None) -> str | None:
    return billing.amount_view((cents, 0, 0, 0) if cents is not None else None)["cash_cny"]


def payments(conn: Connection, scope: Scope, selected: dict[str, dict], now: int, days: list[int]) -> dict:
    """Aggregate the verified ledger in integer cents, with the order date as its time basis."""
    filters, args = scope.where()
    dates = [_local_date(day).isoformat() for day in days]
    time_scope = "(created_at<=? OR created_at IS NULL)"
    time_args = (now,)
    if days:
        time_scope = "(created_at BETWEEN ? AND ? OR (created_at IS NULL AND cycle BETWEEN ? AND ?))"
        time_args = (days[0], now, dates[0][:7], dates[-1][:7])
    bucket = "COALESCE(date(created_at,'unixepoch','+8 hours'),cycle)" if days else "NULL"
    rows = conn.execute(f"""
        SELECT {bucket} AS bucket,category,SUM(CASE WHEN created_at IS NOT NULL THEN cash_cents END) AS cents,
            COUNT(*)-COUNT(CASE WHEN created_at IS NOT NULL THEN cash_cents END) AS needs_review
        FROM billing_orders WHERE {time_scope}{filters} GROUP BY bucket,category
    """, time_args + args)
    amounts = defaultdict(dict)
    for row in rows:
        amounts[row["bucket"]][row["category"]] = row
    project_filter, project_args = scope.where(instances=False)
    syncs = defaultdict(dict)
    for row in conn.execute("SELECT * FROM billing_sync WHERE 1=1" + project_filter, project_args):
        syncs[row["project_id"]][row["cycle"]] = row
    restore = billing.restored_at(conn)
    result = {}
    for date in dates or [None]:
        selected_amounts = amounts[date]
        reviews = sum(row["needs_review"] for row in selected_amounts.values())
        undated = date is not None and bool(amounts[date[:7]])
        relevant, missing = [], 0
        for pid, project in selected.items():
            records = syncs[pid]
            if date is not None:
                expected = [date[:7]] if project["current"] or date[:7] in records else []
            else:
                expected = set(records) | (set(cycles(_local_date(now))) if project["current"] else set())
            relevant.extend(records[cycle] for cycle in expected if cycle in records and records[cycle]["synced_at"] is not None)
            missing += sum(cycle not in records or records[cycle]["synced_at"] is None
                           or records[cycle]["synced_at"] < restore or bool(records[cycle]["error"]) for cycle in expected)
        known = [row["cents"] for row in selected_amounts.values() if row["cents"] is not None]
        total = sum(known) if known or (relevant and not reviews and not undated) else None
        result[date] = {
            "cash_paid_cny": _cash(total),
            "cash_paid_by_category_cny": {category: _cash(selected_amounts[category]["cents"]
                                           if category in selected_amounts else 0 if relevant and not undated else None)
                                          for category in CATEGORIES},
            "earliest_synced_cycle": min((row["cycle"] for row in relevant), default=None),
            "last_synced_at": max((row["synced_at"] for row in relevant), default=None),
            "missing_project_cycles": missing,
            "review_order_count": reviews,
            "status": "pending" if not (relevant or known) else "partial" if missing or reviews or undated else "ready",
        }
    return result


def today_estimate(conn: Connection, scope: Scope, selected: dict[str, dict], now: int) -> dict:
    reports = []
    for pid, project in selected.items():
        report = dashboard_cost_estimate.read(conn, pid, now, scope.instance_id)
        if project["current"] or report["status"] != "pending":
            reports.append(report)

    def amount(field: str) -> str | None:
        known = [Decimal(row[field]) for row in reports if row[field] is not None]
        return format(sum(known), ".4f") if known else None

    statuses = {row["status"] for row in reports}
    status = "partial" if len(statuses) > 1 else next(iter(statuses), "pending")
    if "review" in statuses:
        status = "review"
    return {
        "date": _local_date(now).isoformat(), "status": status, "total_cny": amount("total_cny"),
        "compute_cny": amount("compute_cny"), "storage_cny": amount("storage_cny"),
        "compute_data_through": max((row["compute_data_through"] for row in reports if row["compute_data_through"] is not None), default=None),
        "storage_data_through": max((row["storage_data_through"] for row in reports if row["storage_data_through"] is not None), default=None),
    }


def metrics(conn: Connection, project_id: str, instance_id: str, metric: str | None, running: bool,
            now: int, since: int, until: int, limit: int, offset: int) -> dict:
    settings = storage.get_settings(conn)
    available_from = now - min(settings["retention_days"], RETENTION_DAYS) * 86400
    start = max(since, available_from)
    condition = "project_id=? AND instance_id=? AND value BETWEEN 0 AND 100"
    selected = [METRICS[metric]] if metric is not None else list(METRICS.values())
    condition += " AND metric IN (" + ",".join("?" for _ in selected) + ")"
    args = (project_id, instance_id, *selected)
    latest = conn.execute(f"SELECT MAX(sampled_at) FROM metrics WHERE {condition} AND sampled_at>=? AND sampled_at<=?",
                          (*args, available_from, now)).fetchone()[0]
    condition += " AND sampled_at>=? AND sampled_at<=?"
    window_args = (*args, start, until)
    rows = list(conn.execute(f"""SELECT metric,label,sampled_at,value FROM metrics WHERE {condition}
                                ORDER BY sampled_at DESC,metric,label LIMIT ? OFFSET ?""",
                             (*window_args, limit + 1, offset)))
    snapshot = storage.snapshot(conn, "metrics", project_id)
    max_age = 2 * settings["collection_seconds"]
    state = source_status(snapshot, now, max_age)
    if latest is not None and (state != "ready" or (running and now - latest > max_age)):
        state = "partial"
    elif latest is None:
        state = "pending"
    return {
        "items": [{"metric": _METRIC_NAMES[row["metric"]], "sampled_at": row["sampled_at"],
                   "value": row["value"], "unit": "percent",
                   "series_id": hashlib.sha256(json.dumps((project_id, instance_id, row["label"])).encode()).hexdigest()[:24]
                   if row["label"] else "host"} for row in rows[:limit]],
        "next_offset": offset + limit if len(rows) > limit else None,
        "since": min(start, until), "until": until, "available_from": available_from, "last_sample_at": latest,
        "last_synced_at": snapshot["success_at"], "status": state,
    }


def trend_days(period: int, now: int) -> list[int]:
    today = _local_date(now)
    return [_midnight(today - timedelta(days=offset)) for offset in reversed(range(period))]
