"""MCP projections of cached GPU data and background receipts."""

from collections.abc import Callable, Iterable
from sqlite3 import Connection
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from mcp.types import ToolAnnotations
from pydantic import Field

from gpu_console import storage
from gpu_console.adapters.compshare import METRICS
from gpu_console.application import availability, instance_reads, rental_plan
from gpu_console.application.tasks import RunBusiness, RunState, TaskStore, current_shutdown_review, shutdown_cleanup_pending
from gpu_console.application.watches import catalog_view
from gpu_console.config import Config
from gpu_console.domain.billing import Basis
from gpu_console.mcp.common import RequestId, mutate, page
from gpu_console.mcp.server import ConsoleMCPServer
from gpu_console.storage import cardless, catalog, dashboard_cost, dashboard_usage, refresh

Id = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
Limit = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0, le=2**31 - 1)]
Timestamp = Annotated[int, Field(gt=0, le=2**31 - 1)]
AvailabilityKey = Annotated[str, Field(min_length=1, max_length=512)]
GpuModel = Annotated[str, Field(min_length=1, max_length=100)]
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
QUEUE_READ = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)
UPDATE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)

INSTANCE_FIELDS = (
    "id", "name", "project_id", "region", "zone", "state", "machine_type", "instance_type", "gpu_mode",
    "gpu", "gpu_model", "graphics_memory_gb", "cpu", "memory_gb", "cpu_platform", "os_name", "image_id",
    "image_name", "charge_type", "instance_price_per_hour", "disk_price_per_hour", "image_price_per_hour",
    "create_time", "start_time", "stop_time", "updated_at", "expire_time", "release_time", "scheduler_stop_time",
    "scheduler_status",
    "support_without_gpu_start", "cardless_profiles", "without_gpu_spec", "cardless_hourly_cny", "cardless_rate_source",
    "stock", "active_operation", "archive_status", "archived_at", "release_run_id",
)


class RunTarget(TypedDict, total=False):
    instance_id: str
    region: str
    zone: str
    boot_mode: str
    without_gpu_spec: str
    shutdown_at: int
    expected_stop_at: int
    shutdown_after_seconds: int


class RunTrigger(TypedDict, total=False):
    automation_rule_id: str
    kind: str
    sampled_at: int | None
    due_at: int | None


class ShutdownReview(TypedDict):
    checked_at: int
    outcome: Literal["absent", "changed", "still_present", "unknown", "matching", "stopped", "different", "kept"]
    resolved: NotRequired[bool]
    original_shutdown_at: NotRequired[int | None]
    cloud_shutdown_at: NotRequired[int | None]
    instance_state: NotRequired[str | None]
    schedule_known: NotRequired[bool]
    stop_time: NotRequired[int | None]
    detail: NotRequired[str | None]


class InstanceReview(TypedDict, total=False):
    checked_at: int
    state: str | None
    start_time: int | None
    stop_time: int | None
    boot_mode: str | None
    detail: str | None


class PurchaseReview(TypedDict):
    outcome: Literal["not_purchased"]
    checked_at: int


class RunResult(TypedDict, total=False):
    instance_id: str | None
    region: str | None
    zone: str | None
    gpu_model: str | None
    disposition: str
    cloud_code: str | None
    cloud_request_id: str | None
    quote: str
    quoted_at: int
    quote_request_id: str | None
    catalog_spec_id: str
    checked_at: int | None
    capacity_wait_since: int
    capacity_attempts: int
    shutdown_at: int
    cloud_shutdown_at: int | None
    shutdown_confirmation: str
    shutdown_outcome: str
    actual_stop_at: int | None
    shutdown_cause: str
    stop_run_id: str | None
    shutdown_cleanup_pending: bool
    shutdown_cutoff_reached: bool
    purchase_binding_conflict: bool
    release_confirmation: bool | str
    released_at: int
    automation_reminded: bool
    instance_recheck_pending: bool
    boot_mode: str
    without_gpu_spec: str
    observed_boot_mode: str | None
    observed_without_gpu_spec: str | None
    storage_state: str
    shutdown_review: ShutdownReview
    instance_review: InstanceReview
    purchase_review: PurchaseReview
    release_time_before: int | None
    release_time_after: int | None
    keepalive_started_at: int
    keepalive_stop_due_at: int
    keepalive_stop_requested_at: int


class RecentOperation(TypedDict):
    action: str
    state: str
    request_id: str | None
    cloud_code: str | None
    created_at: int
    updated_at: int


class RunView(TypedDict):
    id: str
    name: str
    kind: str
    task_id: str | None
    source_task_id: str | None
    project_id: str
    state: RunState
    phase: str | None
    reason: str | None
    stopped: int
    scheduled_at: int
    deadline_at: int
    next_check: int
    updated_at: int
    created_at: int
    business: NotRequired[RunBusiness]
    shutdown_reviewable: NotRequired[bool]
    shutdown_followup_id: NotRequired[str]
    warning_dismissed: NotRequired[bool]
    start_attempts: NotRequired[int]
    purchase_attempts: NotRequired[int]
    target: RunTarget
    trigger: NotRequired[RunTrigger]
    result: RunResult
    recent_operations: NotRequired[list[RecentOperation]]


class RunPage(TypedDict):
    items: list[RunView]
    count: int
    has_more: bool
    next_offset: int | None


RefreshKind = Literal["projects", "catalog", "instances", "stock", "images", "pool"]


class RefreshQueued(TypedDict):
    id: str
    project_id: str | None
    queued: bool


class RefreshOutcome(TypedDict):
    scope: str
    finished_at: int | None
    error: str | None


class RefreshReceipt(TypedDict):
    id: str
    kind: RefreshKind | Literal["storage", "cfs"]
    project_id: str | None
    requested_at: int
    state: Literal["queued", "failed", "succeeded"]
    outcomes: list[RefreshOutcome]


def _select(item: dict, fields: Iterable[str]) -> dict[str, Any]:
    return {field: item[field] for field in fields if field in item}


def _metadata(snapshot: dict) -> dict[str, Any]:
    return _select(snapshot, ("success_at", "error"))


def _instance(item: dict) -> dict[str, Any]:
    data = _select(item, INSTANCE_FIELDS)
    if isinstance(item.get("disks"), list):
        data["disks"] = [_select(disk, ("purpose", "type", "size_gb")) for disk in item["disks"] if isinstance(disk, dict)]
    if isinstance(item.get("utilization"), dict):
        usage = item["utilization"]
        data["utilization"] = _select(usage, ("cpu", "memory")) | {
            "gpus": [_select(card, ("utilization", "memory")) for card in usage.get("gpus", []) if isinstance(card, dict)],
        }
    return data


def _project(conn, project_id: str) -> None:
    if not catalog.project_known(conn, project_id):
        raise ValueError("项目目录中没有该项目，请检查项目 ID 或刷新项目列表")


def _image_scope(conn, project_id: str, region: str, zone: str) -> None:
    _project(conn, project_id)
    if not catalog.location_known(conn, region, zone):
        raise ValueError("可用区目录中没有该地域和可用区，请先刷新库存目录")


def public_run(run: dict) -> RunView:
    data = _select(run, RunView.__annotations__)
    snapshot, result = run["snapshot"], run["result"]
    data["target"] = _select(snapshot.get("config", {}), RunTarget.__annotations__)
    if snapshot.get("trigger"):
        data["trigger"] = _select(snapshot["trigger"], RunTrigger.__annotations__)
    data["result"] = _select(result, RunResult.__annotations__)
    for name, evidence, fields in (
        ("shutdown_review", current_shutdown_review(result), ShutdownReview.__annotations__),
        ("instance_review", result.get("instance_review"), InstanceReview.__annotations__),
        ("purchase_review", result.get("purchase_review"), PurchaseReview.__annotations__),
    ):
        if evidence:
            data["result"][name] = _select(evidence, fields)
        else:
            data["result"].pop(name, None)
    if "operations" in run:
        data["recent_operations"] = [
            _select(operation, RecentOperation.__annotations__)
            for operation in run["operations"][-20:]
        ]
    return data


def register(server: ConsoleMCPServer, config: Config) -> None:
    store = TaskStore(config.db)

    @server.scoped_tool("read", name="gpu_list_projects", annotations=READ)
    def list_projects(limit: Limit = 50, offset: Offset = 0) -> dict[str, Any]:
        """List CompShare projects using the most recent successful project snapshot."""
        with storage.connect(config.db) as conn:
            snapshot = storage.snapshot(conn, "projects")
        return page([_select(item, ("id", "name")) for item in snapshot["data"]], limit, offset) | _metadata(snapshot)

    @server.scoped_tool("read", name="gpu_list_instances", annotations=READ)
    def list_instances(
        project_id: Id, state: str | None = None, region: Id | None = None,
        zone: Id | None = None, limit: Limit = 50, offset: Offset = 0, view: Literal["active", "archived"] = "active",
    ) -> dict[str, Any]:
        """按项目查看活动实例或已归档的实例。归档包括已确认释放和暂未出现在清单中的记录。"""
        with storage.connect(config.db) as conn, storage.transaction(conn, immediate=False):
            _project(conn, project_id)
            snapshot = instance_reads.active_snapshot(conn, project_id) if view == "active" else instance_reads.archived_snapshot(conn, project_id)
        filters = {"state": state, "region": region, "zone": zone}
        items = [_instance(item) for item in snapshot["data"]
                 if all(value is None or item.get(field) == value for field, value in filters.items())]
        return page(items, limit, offset) | _metadata(snapshot) | {"view": view}

    @server.scoped_tool("read", name="gpu_get_instance", annotations=READ)
    def get_instance(project_id: Id, instance_id: Id) -> dict[str, Any]:
        """查看项目内实例的状态、规格、费用、关机预约或归档回执。"""
        with storage.connect(config.db) as conn, storage.transaction(conn, immediate=False):
            item, snapshot = instance_reads.detail(conn, project_id, instance_id)
            if "archive_status" not in item:
                item = item | {"cardless_profiles": cardless.options_for(item, cardless.profiles(conn))}
            sampled = conn.execute(
                "SELECT MAX(sampled_at) FROM metrics WHERE project_id=? AND instance_id=?", (project_id, instance_id),
            ).fetchone()[0]
            cleanup = shutdown_cleanup_pending(conn, project_id, instance_id)
        result = {"instance": _instance(item), "last_sample_at": sampled} | _metadata(snapshot)
        if cleanup:
            result["shutdown_cleanup_pending"] = True
        return result

    @server.scoped_tool("read", name="gpu_get_metrics", annotations=READ)
    def get_metrics(
        project_id: Id, instance_id: Id, metric: str | None = None,
        since: Timestamp | None = None, until: Timestamp | None = None, limit: Limit = 50, offset: Offset = 0,
    ) -> dict[str, Any]:
        """Get paged monitoring samples. Times are Unix seconds; without dates the latest hour is used."""
        if metric is not None and metric not in METRICS:
            raise ValueError("未知监控指标，可用值为 " + "、".join(sorted(METRICS)))
        until = until if until is not None else storage.now()
        since = since if since is not None else max(1, until - 3600)
        if until < since:
            raise ValueError("监控结束时间不能早于开始时间")
        with storage.connect(config.db) as conn, storage.transaction(conn, immediate=False):
            instance_reads.detail(conn, project_id, instance_id)
            samples = """FROM metrics WHERE project_id=? AND instance_id=? AND sampled_at BETWEEN ? AND ?
                         AND (? IS NULL OR metric=?)"""
            parameters = (project_id, instance_id, since, until, metric, metric)
            rows = conn.execute(
                "SELECT metric,label,sampled_at,value " + samples
                + " ORDER BY sampled_at DESC,metric,label LIMIT ? OFFSET ?", (*parameters, limit, offset),
            )
            items = [dict(row) for row in rows]
            total = conn.execute("SELECT COUNT(*) " + samples, parameters).fetchone()[0]
            snapshot = storage.snapshot(conn, "metrics", project_id)
        next_offset = offset + len(items)
        return {"items": items, "count": len(items), "total": total, "since": since, "until": until,
                "has_more": next_offset < total, "next_offset": next_offset if next_offset < total else None} | _metadata(snapshot)

    @server.scoped_tool("read", name="gpu_list_locations", annotations=READ)
    def list_locations(region: Id | None = None, limit: Limit = 50, offset: Offset = 0) -> dict[str, Any]:
        """List catalog region and zone identifiers, optionally filtered by region."""
        with storage.connect(config.db) as conn:
            snapshot = catalog.locations(conn)
        items = [item for item in snapshot["data"] if region is None or item.get("region") == region]
        return page(items, limit, offset) | _metadata(snapshot)

    @server.scoped_tool("read", name="gpu_get_usage_summary", annotations=READ)
    def usage_summary(project_id: Id, range: Literal["today", "7d", "30d"] = "7d") -> dict[str, Any]:
        """Summarize measured GPU-hours, utilization, coverage and automation receipts in Beijing time."""
        with storage.connect(config.db) as conn:
            _project(conn, project_id)
            return dashboard_usage.summary(conn, project_id, range, storage.now())

    @server.scoped_tool("read", name="gpu_get_cost_summary", annotations=READ)
    def cost_summary(
        project_id: Id, range: dashboard_usage.UsageRange = "7d", instance_id: Id | None = None,
        include_details: bool = True, basis: Basis = "order_date",
    ) -> dict[str, Any]:
        """Summarize paid CompShare bills, today's unbilled estimates, and observed GPU hours in Beijing time.

        Set include_details=false for totals only. Estimates are separate from paid amounts.
        """
        with storage.connect(config.db) as conn:
            _project(conn, project_id)
            return dashboard_cost.summary(conn, project_id, range, storage.now(), instance_id,
                                          include_details=include_details, basis=basis)

    @server.scoped_tool("read", name="gpu_plan_gpu_rental", annotations=READ)
    def plan_gpu_rental(project_id: Id, plan: rental_plan.RentalRequest) -> dict[str, Any]:
        """Compare when to seek GPU capacity before a training deadline. Times are Unix seconds in the next 24 hours.

        Each candidate selects a project watch or a region, zone and pool. Optional compute rates are CNY per
        instance-hour. Inventory replay is historical evidence. This tool never creates or starts an instance.
        """
        with storage.connect(config.db) as conn:
            _project(conn, project_id)
            return rental_plan.plan(conn, project_id, plan, storage.now())

    @server.scoped_tool("read", name="gpu_get_availability_trends", annotations=READ)
    def availability_trends(
        source: availability.TrendSource = "pool", project_id: Id | None = None,
        key: AvailabilityKey | None = None,
        gpu_model: GpuModel | None = None,
        region: Id | None = None, zone: Id | None = None, instance_type: Literal["uhost", "spot"] | None = None,
        limit: Limit = 20, offset: Offset = 0, include_hourly: bool = False,
        card_threshold: availability.CardThreshold = 1,
    ) -> dict[str, Any]:
        """Compare seven days of actual platform scheduling checks and GPU pool counts.

        Pool trends list only pools with catalog configurations for the exact card_threshold. One
        schedulable configuration for that count is sufficient. Watches match the saved GPU, CPU and memory combination.
        Pass project_id for project-specific evidence; watches require it. Use an item key for detail
        and include_hourly for dated hourly buckets.
        """
        with storage.connect(config.db) as conn:
            result = availability.query(
                conn, source=source, now=storage.now(), project_id=project_id, key=key,
                gpu_model=gpu_model, region=region, zone=zone, instance_type=instance_type, limit=limit, offset=offset,
                card_threshold=card_threshold,
            )
        if result["detail"] is not None and not include_hourly:
            result["detail"].pop("hours", None)
        next_offset = offset + len(result["items"])
        return result | {"next_offset": next_offset if next_offset < result["total"] else None}

    @server.scoped_tool("read", name="gpu_list_inventory", annotations=READ)
    def list_inventory(
        region: Id | None = None, zone: Id | None = None, gpu_model: str | None = None,
        limit: Limit = 20, offset: Offset = 0, source: Literal["catalog", "pool"] = "catalog",
        project_id: Id | None = None,
    ) -> dict[str, Any]:
        """Use source=pool for official remaining card counts and update times for pools listed in the catalog.

        The catalog source includes the latest scheduling check for each configuration in the selected project.
        """
        with storage.connect(config.db) as conn, storage.transaction(conn, immediate=False):
            now = storage.now()
            snapshot = availability.pool_snapshot(conn, now) if source == "pool" else catalog_view(conn, now, project_id)
        items = []
        for item in snapshot["data"]:
            if (region and item.get("region") != region) or (zone and item.get("zone") != zone):
                continue
            if gpu_model and gpu_model.casefold() not in str(item.get("gpu_model") or "").casefold():
                continue
            items.append(item if source == "pool" else _select(
                item, ("region", "zone", "zone_name", "gpu_model", "instance_type", "status", "specs",
                       "disks", "graphics_memory_gb"),
            ))
        return page(items, limit, offset) | _metadata(snapshot)

    @server.scoped_tool("read", name="gpu_list_images", annotations=READ)
    def list_images(
        project_id: Id, region: Id, zone: Id,
        kind: Literal["system", "app", "custom", "shared"] | None = None, limit: Limit = 50, offset: Offset = 0,
    ) -> dict[str, Any]:
        """List images in a project and location, with independent freshness per catalog category."""
        with storage.connect(config.db) as conn:
            _image_scope(conn, project_id, region, zone)
            snapshots = catalog.image_snapshots(conn, project_id, region, zone)
        kinds = (kind,) if kind else catalog.IMAGE_KINDS
        fields = ("id", "name", "kind", "status", "size_gb", "gpu_source_type", "paid", "runtime", "framework",
                  "framework_version", "os_version", "python_version", "cuda_version", "software")
        items = [_select(item, fields) for image_kind in kinds for item in snapshots[image_kind]["data"]]
        return page(items, limit, offset) | {"sources": {image_kind: _metadata(snapshots[image_kind]) for image_kind in kinds},
                                             "refresh_id": snapshots["refresh_id"]}

    @server.scoped_tool("manage", name="gpu_refresh_data", annotations=QUEUE_READ)
    def refresh_data(
        kind: RefreshKind, request_id: RequestId,
        project_id: Id | None = None, region: Id | None = None, zone: Id | None = None, watch_id: Id | None = None,
    ) -> RefreshQueued:
        """排队同步数据。images 需要项目、地域和可用区，instances 和 stock 需要项目。stock 可指定关注项。

        用返回的 id 作为 refresh_id，连同相同的 project_id 调用 gpu_get_refresh 查看结果。
        """
        from gpu_console.api.resources import Refresh, refresh as queue_refresh

        def execute(conn) -> dict[str, Any]:
            if kind == "images":
                if project_id is None or region is None or zone is None or watch_id is not None:
                    raise ValueError("刷新镜像须提供项目、地域和可用区")
                _image_scope(conn, project_id, region, zone)
                receipt = {"id": catalog.queue_images(conn, project_id, region, zone), "queued": True}
            else:
                if region is not None or zone is not None or (kind in {"projects", "catalog", "pool"} and project_id is not None):
                    raise ValueError("刷新类型和范围参数不匹配")
                if project_id is not None:
                    _project(conn, project_id)
                receipt = queue_refresh(Refresh(kind=kind, project_id=project_id, watch_id=watch_id), conn)
            return receipt | {"project_id": project_id}

        return mutate(config, "refresh_data", request_id,
                      {"kind": kind, "project_id": project_id, "region": region, "zone": zone, "watch_id": watch_id},
                      execute, allow_read_only=True)

    @server.scoped_tool("read", name="gpu_get_refresh", annotations=READ)
    def get_refresh(refresh_id: Id, project_id: Id | None = None) -> RefreshReceipt:
        """查看同步回执。项目内的同步须传相同 project_id。state 及每个 scope 的结果说明同步是否完成。"""
        with storage.connect(config.db) as conn:
            receipt = refresh.get(conn, refresh_id)
        if receipt is None or receipt["project_id"] != project_id:
            raise ValueError("此范围内的同步回执不存在或已过期")
        return receipt

    @server.scoped_tool("read", name="gpu_list_runs", annotations=READ)
    def list_runs(
        project_id: Id, task_id: Id | None = None, instance_id: Id | None = None,
        automation_rule_id: Id | None = None, limit: Limit = 50, offset: Offset = 0, attention: bool = False,
    ) -> RunPage:
        """按项目分页查看运行。attention=true 只返回任务中心的待处理事项。用 gpu_get_run 查看单次运行证据。"""
        runs = store.list_runs(project_id, task_id, instance_id, attention=attention,
                              automation_rule_id=automation_rule_id, limit=limit + 1, offset=offset)
        items = [public_run(run) for run in runs[:limit]]
        has_more = len(runs) > limit
        return {"items": items, "count": len(items), "has_more": has_more,
                "next_offset": offset + len(items) if has_more else None}

    @server.scoped_tool("read", name="gpu_get_run", annotations=READ)
    def get_run(project_id: Id, run_id: Id) -> RunView:
        """读取单次运行的业务状态和回执。shutdown_followup_id 指向关联关机运行，库存结果的 catalog_spec_id 指向目录规格。"""
        return public_run(store.get_run(run_id, project_id=project_id))

    def control_run(
        operation: str, project_id: str, run_id: str, request_id: str, change: Callable[[], dict],
        *, allow_read_only: bool = False, **fields: object,
    ) -> RunView:
        def execute(conn: Connection) -> RunView:
            if not conn.execute("SELECT 1 FROM task_runs WHERE id=? AND project_id=?", (run_id, project_id)).fetchone():
                raise ValueError("此项目下没有该运行记录")
            change()
            return public_run(store.get_run(run_id, project_id=project_id, include_details=False))

        return mutate(config, operation, request_id, {"project_id": project_id, "run_id": run_id, **fields},
                      execute, allow_read_only=allow_read_only)

    @server.scoped_tool("manage", name="gpu_cancel_run", annotations=UPDATE)
    def cancel_run(project_id: Id, run_id: Id, request_id: RequestId) -> RunView:
        """停止符合条件的运行的后续尝试，保留已提交操作的回读。通过 gpu_get_run 查看当前结果。"""
        return control_run("cancel_run", project_id, run_id, request_id, lambda: store.cancel_action(run_id))

    @server.scoped_tool("manage", name="gpu_recheck_run", annotations=QUEUE_READ)
    def recheck_run(project_id: Id, run_id: Id, request_id: RequestId) -> RunView:
        """排队读取待核对的实例或采购结果。通过 gpu_get_run 查看证据。"""
        return control_run("recheck_run", project_id, run_id, request_id, lambda: store.queue_instance_recheck(run_id),
                           allow_read_only=True)

    @server.scoped_tool("manage", name="gpu_review_shutdown_run", annotations=QUEUE_READ)
    def review_shutdown_run(
        project_id: Id, run_id: Id, request_id: RequestId,
        keep_stop_at: Annotated[Timestamp, Field(strict=True, description="用户确认保留的云端预约时间，Unix 秒")] | None = None,
    ) -> RunView:
        """排队核对关机预约或取消预约的结果。只有用户确认保留已读到的不同预约时才传 keep_stop_at。通过 gpu_get_run 查看核对证据。"""
        return control_run("review_shutdown_run", project_id, run_id, request_id,
                           lambda: store.queue_shutdown_review(run_id, keep_stop_at),
                           allow_read_only=True, keep_stop_at=keep_stop_at)
