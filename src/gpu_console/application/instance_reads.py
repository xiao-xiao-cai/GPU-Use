"""Read active and archived instances consistently across the console entry points."""

from sqlite3 import Connection

from gpu_console import storage
from gpu_console.storage import cardless, instance_assets, instance_history


class InstanceSyncRequired(ValueError):
    """The instance is absent from an incomplete project snapshot."""


def active_snapshot(conn: Connection, project_id: str) -> dict:
    snapshot = storage.snapshot(conn, "instances", project_id)
    released = {row[0] for row in conn.execute(
        "SELECT instance_id FROM instance_history WHERE project_id=? AND state='released'", (project_id,),
    )}
    rows = [row | {"project_id": project_id} for row in snapshot["data"]
            if row.get("project_id", project_id) == project_id and row["id"] not in released
            and row.get("state") not in instance_history.TERMINAL]
    now = storage.now()
    stock = instance_assets.project_stock(conn, rows, now)
    operations = instance_assets.active_operations(conn, project_id, now)
    profiles = cardless.profiles(conn)
    return snapshot | {"data": [
        row | {"stock": stock.get(row["id"]), "active_operation": operations.get(row["id"]),
               "cardless_profiles": cardless.options_for(row, profiles)}
        for row in rows
    ]}


def archived_snapshot(conn: Connection, project_id: str) -> dict:
    return {"data": instance_history.list_project(conn, project_id), "success_at": storage.now(), "error": None}


def active_instance(conn: Connection, project_id: str, instance_id: str) -> tuple[dict, dict]:
    if instance_history.released(conn, project_id, instance_id):
        raise KeyError("该实例已释放")
    snapshot = storage.snapshot(conn, "instances", project_id)
    for item in snapshot["data"]:
        if item.get("id") == instance_id and item.get("project_id", project_id) == project_id:
            if item.get("state") in instance_history.TERMINAL:
                raise KeyError("该实例已释放")
            return item | {"project_id": project_id}, snapshot
    if snapshot["success_at"] is None or snapshot["error"]:
        raise InstanceSyncRequired("实例清单待同步，请刷新该项目实例")
    raise KeyError("该项目下找不到指定实例")


def detail(conn: Connection, project_id: str, instance_id: str) -> tuple[dict, dict]:
    archived = instance_history.get(conn, project_id, instance_id)
    if archived is not None:
        return archived, {"success_at": archived["archived_at"], "error": None}
    return active_instance(conn, project_id, instance_id)
