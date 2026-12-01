"""Versioned, read-only HTTP API and its separate administrator Key routes."""

import hashlib
import json
from collections.abc import Iterator
from functools import cache
from sqlite3 import Connection, OperationalError
from typing import Annotated, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.openapi.utils import get_openapi
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from gpu_console import storage
from gpu_console.api.auth import require_session
from gpu_console.storage import public_data as data, public_keys
from gpu_console.storage.dashboard_usage import PERIOD_DAYS, UsageRange, _local_date

PREFIX = "/api/public/v1"


class ErrorResponse(BaseModel):
    detail: str


router = APIRouter(prefix=PREFIX, responses={
    401: {"description": "A valid data API Key is required", "model": ErrorResponse},
    404: {"description": "The requested resource was not found", "model": ErrorResponse},
    422: {"description": "Invalid query parameters", "model": ErrorResponse},
    503: {"description": "Local data temporarily unavailable", "model": ErrorResponse},
})
key_router = APIRouter(prefix="/api/public-keys", dependencies=[Depends(require_session)])
bearer = HTTPBearer(auto_error=False, scheme_name="DataAPIKey", bearerFormat="gpu_read_…")
Id = Annotated[str, StringConstraints(min_length=1, max_length=128)]
KeyId = Annotated[str, Path(pattern=public_keys.KEY_ID_PATTERN)]
State = Literal["ready", "partial", "pending"]
Metric = Literal["gpu_utilization", "gpu_memory_utilization", "cpu_utilization", "memory_utilization"]
MAX_SQLITE_INTEGER = 2**63 - 1


def authorized_read(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Iterator[tuple[Connection, int]]:
    now = storage.now()
    unauthorized = HTTPException(401, "需要有效的数据开放 Key", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None or not public_keys.TOKEN_PATTERN.fullmatch(credentials.credentials):
        raise unauthorized
    try:
        with storage.connect(request.app.state.config.db, read_only=True) as conn, storage.transaction(conn, immediate=False):
            if not public_keys.authenticate(conn, credentials.credentials, now):
                raise unauthorized
            yield conn, now
    except OperationalError as error:
        raise HTTPException(503, "数据暂时不可用，请稍后重试") from error


PublicRead = Annotated[tuple[Connection, int], Depends(authorized_read)]


class ScopeQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: Id | None = None
    instance_id: Id | None = None

    @model_validator(mode="after")
    def instance_requires_project(self) -> Self:
        if self.instance_id is not None and self.project_id is None:
            raise ValueError("查询实例需要 project_id")
        return self

    def resolve(self, conn: Connection) -> tuple[data.Scope, dict[str, dict]]:
        return _scope(conn, self.project_id, self.instance_id)


class TrendQuery(ScopeQuery):
    range: UsageRange = "30d"


class PageQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=2**31 - 1)

    def page(self, items: list[dict]) -> dict:
        entries = items[self.offset:self.offset + self.limit]
        next_offset = self.offset + len(entries)
        return {"items": entries, "total": len(items), "next_offset": next_offset if next_offset < len(items) else None}


class InstanceListQuery(PageQuery):
    project_id: Id | None = None
    view: Literal["current", "archived"] = "current"


class InstanceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: Id


class MetricQuery(InstanceQuery):
    metric: Metric | None = None
    since: int | None = Field(default=None, ge=0, le=MAX_SQLITE_INTEGER, description="Unix seconds, inclusive")
    until: int | None = Field(default=None, ge=0, le=MAX_SQLITE_INTEGER, description="Unix seconds, inclusive")
    limit: int = Field(default=100, ge=1, le=1000)
    cursor: str | None = Field(default=None, max_length=104, pattern=r"^(?:[0-9]{1,19}\.){4}[0-9a-f]{24}$",
                               description="next_cursor from the previous page, using the same instance and metric")

    def cursor_context(self, instance_id: str, since: int, until: int) -> str:
        encoded = json.dumps((self.project_id, instance_id, self.metric, since, until)).encode()
        return hashlib.sha256(encoded).hexdigest()[:24]

    def window(self, instance_id: str, now: int) -> tuple[int, int, tuple[int, int] | None]:
        if self.cursor is None:
            until = now if self.until is None else self.until
            since = max(0, until - 3600) if self.since is None else self.since
            after = None
        else:
            start, end, timestamp, row_id, context = self.cursor.split(".")
            since, until, sampled_at, sample_id = map(int, (start, end, timestamp, row_id))
            if (context != self.cursor_context(instance_id, since, until)
                    or self.since not in (None, since) or self.until not in (None, until)
                    or not since <= sampled_at <= until or not 0 < sample_id <= MAX_SQLITE_INTEGER):
                raise HTTPException(422, "监控游标与查询范围不匹配")
            after = sampled_at, sample_id
        if not since < until <= now or until - since > 30 * 86400:
            raise HTTPException(422, "监控范围须为有效的过去时段，跨度至多 30 天")
        return since, until, after


class Project(BaseModel):
    project_id: str
    name: str | None
    current: bool


class Instance(BaseModel):
    project_id: str
    instance_id: str
    name: str | None
    current: bool
    state: str | None
    gpu_model: str | None
    gpu_count: int | None
    gpu_mode: str | None
    observed_at: int | None


class ProjectPage(BaseModel):
    items: list[Project]
    total: int
    next_offset: int | None
    status: State
    last_synced_at: int | None


class InstancePage(BaseModel):
    items: list[Instance]
    total: int
    next_offset: int | None
    status: State


class InstanceDetail(BaseModel):
    instance: Instance
    status: State


class Usage(BaseModel):
    gpu_hours: float | None
    average_gpu_utilization: float | None = Field(description="Percentage weighted by GPU-hours with recorded evidence")
    first_recorded_on: str | None
    last_recorded_on: str | None
    covered_seconds: int
    expected_seconds: int
    status: State


class Payments(BaseModel):
    cash_paid_cny: str | None
    cash_paid_by_category_cny: dict[Literal["compute", "storage", "image", "other"], str | None]
    earliest_synced_cycle: str | None
    last_synced_at: int | None
    missing_project_cycles: int
    review_order_count: int
    status: State


class Estimate(BaseModel):
    date: str
    total_cny: str | None
    compute_cny: str | None
    storage_cny: str | None
    compute_data_through: int | None
    storage_data_through: int | None
    status: State | Literal["review"]


class Report(BaseModel):
    as_of: int
    timezone: Literal["Asia/Shanghai"]
    project_id: str | None
    instance_id: str | None


class Totals(Report):
    payments: Payments
    today_estimate: Estimate
    usage: Usage


class Day(BaseModel):
    date: str
    payments: Payments
    usage: Usage


class Daily(Report):
    range: UsageRange
    days: list[Day]


class Sample(BaseModel):
    metric: Metric
    series_id: str
    unit: Literal["percent"]
    sampled_at: int
    value: float


class MetricPage(BaseModel):
    items: list[Sample]
    next_cursor: str | None
    since: int
    until: int
    available_from: int
    last_sample_at: int | None = Field(description="Latest eligible sample in the effective query window")
    last_synced_at: int | None
    status: State


class KeyDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    days: Literal[7, 30, 90] | None = 90


def _scope(conn: Connection, project_id: str | None, instance_id: str | None = None) -> tuple[data.Scope, dict[str, dict]]:
    selected, _ = data.projects(conn)
    if project_id is not None:
        if project_id not in selected:
            raise KeyError("找不到该项目")
        selected = {project_id: selected[project_id]}
    return data.Scope(project_id, instance_id), selected


@router.get("/summary", summary="Account, project or instance lifetime totals", response_model=Totals)
def summary(query: Annotated[ScopeQuery, Query()], read: PublicRead) -> dict:
    conn, now = read
    scope, selected = query.resolve(conn)
    usage = data.usage(conn, scope, selected, now, [])[None]
    return {"as_of": now, "timezone": "Asia/Shanghai", **query.model_dump(),
            "payments": data.payments(conn, scope, selected, now, [])[None],
            "usage": usage,
            "today_estimate": data.today_estimate(conn, scope, selected, now)}


@router.get("/daily", summary="Recent daily cash payments and GPU-hours", response_model=Daily)
def daily(query: Annotated[TrendQuery, Query()], read: PublicRead) -> dict:
    conn, now = read
    scope, selected = query.resolve(conn)
    days = data.trend_days(PERIOD_DAYS[query.range], now)
    usage = data.usage(conn, scope, selected, now, days)
    payments = data.payments(conn, scope, selected, now, days)
    dates = [_local_date(day).isoformat() for day in days]
    return {"as_of": now, "timezone": "Asia/Shanghai", **query.model_dump(),
            "days": [{"date": date, "payments": payments[date], "usage": usage[day]} for day, date in zip(days, dates)]}


@router.get("/projects", summary="List current and historical projects", response_model=ProjectPage)
def projects(query: Annotated[PageQuery, Query()], read: PublicRead) -> dict:
    conn, now = read
    items, snapshot = data.projects(conn)
    status = data.source_status(snapshot, now, 2 * storage.get_settings(conn)["catalog_seconds"])
    if status == "pending" and items:
        status = "partial"
    return query.page(sorted(items.values(), key=lambda item: item["project_id"])) | {
        "status": status, "last_synced_at": snapshot["success_at"],
    }


@router.get("/instances", summary="List current or historical instances", response_model=InstancePage)
def instances(query: Annotated[InstanceListQuery, Query()], read: PublicRead) -> dict:
    conn, now = read
    _, selected = _scope(conn, query.project_id)
    items, snapshots = data.instances(conn, selected, query.view == "archived")
    max_age = 2 * storage.get_settings(conn)["collection_seconds"]
    states = {data.source_status(snapshot, now, max_age) for snapshot in snapshots}
    if query.project_id is None:
        catalog = storage.snapshot(conn, "projects")
        states.add(data.source_status(catalog, now, 2 * storage.get_settings(conn)["catalog_seconds"]))
    status = "partial" if len(states) > 1 else next(iter(states), "ready")
    if status == "pending" and items:
        status = "partial"
    return query.page(items) | {"status": status}


@router.get("/instances/{instance_id}", summary="Read a single instance's observed state", response_model=InstanceDetail)
def instance(instance_id: Id, query: Annotated[InstanceQuery, Query()], read: PublicRead) -> dict:
    conn, now = read
    result = data.instance(conn, query.project_id, instance_id)
    status = "ready" if result["state"] in {"Released", "Missing"} else "partial"
    if result["current"]:
        snapshot = storage.snapshot(conn, "instances", query.project_id)
        status = data.source_status(snapshot, now, 2 * storage.get_settings(conn)["collection_seconds"])
    return {"instance": result, "status": status}


@router.get("/instances/{instance_id}/metrics", summary="Read saved monitoring samples", response_model=MetricPage)
def metrics(instance_id: Id, query: Annotated[MetricQuery, Query()], read: PublicRead) -> dict:
    conn, now = read
    item = data.instance(conn, query.project_id, instance_id)
    since, until, after = query.window(instance_id, now)
    result = data.metrics(conn, query.project_id, instance_id, query.metric, item["state"] == "Running",
                          now, since, until, query.limit, after)
    position = result.pop("next_position")
    result["next_cursor"] = None
    if position is not None:
        sampled_at, sample_id = position
        context = query.cursor_context(instance_id, since, until)
        result["next_cursor"] = f"{since}.{until}.{sampled_at}.{sample_id}.{context}"
    return result


@cache
def _openapi() -> dict:
    return get_openapi(title="GPU 实验管理台数据开放 API", version="1.0.0", routes=router.routes)


@router.get("/openapi.json", include_in_schema=False)
def openapi(_read: PublicRead) -> dict:
    return _openapi()


@key_router.get("")
def keys(request: Request) -> list[dict]:
    with storage.connect(request.app.state.config.db) as conn:
        return public_keys.list_keys(conn, storage.now())


@key_router.post("", status_code=201)
def issue(draft: KeyDraft, request: Request) -> dict:
    with storage.connect(request.app.state.config.db) as conn, storage.transaction(conn):
        return public_keys.issue(conn, draft.name, draft.days, storage.now())


@key_router.post("/{key_id}/rotate")
def rotate(key_id: KeyId, draft: KeyDraft, request: Request) -> dict:
    with storage.connect(request.app.state.config.db) as conn, storage.transaction(conn):
        return public_keys.issue(conn, draft.name, draft.days, storage.now(), key_id)


@key_router.delete("/{key_id}", status_code=204)
def revoke(key_id: KeyId, request: Request) -> None:
    with storage.connect(request.app.state.config.db) as conn, storage.transaction(conn):
        public_keys.revoke(conn, key_id, storage.now())
