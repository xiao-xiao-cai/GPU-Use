"""Run one guarded, durable cardless start and stop per platform release cycle."""

from typing import TYPE_CHECKING

from gpu_console import storage
from gpu_console.adapters.compshare import CloudError
from gpu_console.application.task_config import (
    KEEPALIVE_DURATION, KEEPALIVE_KIND, KEEPALIVE_POLL_SECONDS, KEEPALIVE_START_MARGIN,
)
from gpu_console.application.tasks import encode, insert_run, task_snapshot, task_view, termination_pending
from gpu_console.storage import cardless, refresh

if TYPE_CHECKING:
    from gpu_console.worker.tasks import TaskRunner

VERIFY_START = "verify_keepalive_start"
WAIT_STOP = "keepalive_wait_stop"
VERIFY_STOP = "verify_keepalive_stop"
READBACK_SECONDS = 600
STOP_GRACE_SECONDS = 900


def _release_at(instance: dict) -> int | None:
    value = instance.get("release_time")
    return value if type(value) is int and value > 0 else None


def _next_poll(task: dict, now: int, release_at: int | None = None) -> int:
    regular = now + KEEPALIVE_POLL_SECONDS
    if release_at is None:
        return regular
    return min(regular, max(now, release_at - task["schedule"]["lead_seconds"]))


def _instance_problem(instance: dict | None) -> str | None:
    if instance is None:
        return "在平台完整清单中找不到指定实例"
    if instance.get("is_expired") is True:
        return "平台标记实例已过期，请核对到期或欠费状态"
    if instance.get("state") in {"Releasing", "Recycling", "Terminating", "Terminated", "Released", "Deleted", "Reclaimed"}:
        return "平台已开始回收实例或实例已释放"
    if not cardless.eligible(instance):
        return "实例已不符合按量无卡开机条件"
    return None


def poll(runner: "TaskRunner") -> None:
    """Check at most one due definition without holding SQLite open over a cloud read."""
    now = runner.store.now()
    with storage.connect(runner.store.path) as conn:
        row = conn.execute(
            """SELECT t.* FROM tasks t WHERE status='active' AND deleted_at IS NULL AND next_at<=?
              AND json_extract(definition,'$.kind')=? AND NOT EXISTS (
                SELECT 1 FROM task_runs r WHERE r.task_id=t.id AND (r.state IN ('queued','waiting','reconciling')
                  OR (r.state='manual_review' AND r.phase IS NOT NULL))
              ) ORDER BY next_at,id LIMIT 1""", (now, KEEPALIVE_KIND),
        ).fetchone()
    if row is None or runner.cloud is None or runner._writes_disabled():
        return
    task = task_view(row)
    try:
        target = runner._target(task | {"snapshot": task})
    except CloudError:
        with storage.connect(runner.store.path) as conn, storage.transaction(conn):
            conn.execute("UPDATE tasks SET next_at=? WHERE id=? AND status='active' AND version=? AND next_at=?",
                         (now + 60, task["id"], task["version"], task["next_at"]))
        return
    now = runner.store.now()
    problem = _instance_problem(target)
    release_at = _release_at(target) if target and target.get("state") == "Stopped" else None
    due = now if release_at is None else release_at - task["schedule"]["lead_seconds"]
    with storage.connect(runner.store.path) as conn, storage.transaction(conn):
        current = conn.execute("SELECT status,version,next_at FROM tasks WHERE id=?", (task["id"],)).fetchone()
        if (current is None or tuple(current) != ("active", task["version"], task["next_at"])
                or storage.get_settings(conn)["restore_gate"]):
            return
        if not problem and (release_at is None or due > now):
            conn.execute("UPDATE tasks SET next_at=? WHERE id=?", (_next_poll(task, now, release_at), task["id"]))
            return
        config = task["config"]
        project = task["project_id"]
        if not problem and termination_pending(conn, project, config["instance_id"]):
            problem = "实例有待完成的释放操作"
        if not problem and conn.execute(
            """SELECT 1 FROM task_runs r JOIN task_operations o ON o.run_id=r.id
               WHERE r.project_id=? AND json_extract(r.snapshot,'$.kind')=? AND o.action='start'
                 AND o.state IN ('reserved','accepted') AND json_extract(r.snapshot,'$.release_time_before')=?
                 AND json_extract(o.data,'$.instance_id')=? AND json_extract(o.data,'$.region')=?
                 AND json_extract(o.data,'$.zone')=? LIMIT 1""",
            (project, KEEPALIVE_KIND, release_at, config["instance_id"], config["region"], config["zone"]),
        ).fetchone():
            problem = "该回收周期已有保活开机记录，请核对实例状态"
        # Use the actual enqueue time so changing the lead or pausing before dispatch can rearm a round.
        scheduled_at = now
        while conn.execute("SELECT 1 FROM task_runs WHERE task_id=? AND scheduled_at=? AND request_id IS NULL",
                           (task["id"], scheduled_at)).fetchone():
            scheduled_at -= 1
        snapshot = task_snapshot(task) | {"release_time_before": release_at}
        run = insert_run(conn, snapshot, scheduled_at, now)
        result = {"release_time_before": release_at, "instance_id": config["instance_id"],
                  "region": config["region"], "zone": config["zone"]}
        conn.execute("UPDATE tasks SET next_at=NULL,updated_at=? WHERE id=?", (now, task["id"]))
        if problem:
            _finish(runner, conn, run, "failed", problem, result, pause=True)
        elif release_at - now < KEEPALIVE_START_MARGIN:
            _finish(runner, conn, run, "missed", "距离回收不足 2 分钟，已错过本轮保活", result, pause=True)
        else:
            conn.execute("UPDATE task_runs SET result=? WHERE id=?", (encode(result), run["id"]))


def _finish(
    runner: "TaskRunner", conn, run: dict, state: str, reason: str, result: dict, *,
    pause: bool = False, phase: str | None = None, release_at: int | None = None,
) -> None:
    now = runner.store.now()
    if pause:
        result |= {"keepalive_paused": True}
    elif run["result"].get("keepalive_paused"):
        result |= {"keepalive_paused": False}
    if run["result"].get("instance_recheck_pending"):
        result |= {"instance_recheck_pending": False,
                   "instance_review": {"checked_at": now, "detail": reason}}
    runner._write_transition(conn, run, state, reason, result, phase=phase)
    row = conn.execute("SELECT * FROM tasks WHERE id=? AND status='active'", (run["task_id"],)).fetchone()
    if row is not None:
        if pause:
            conn.execute("UPDATE tasks SET status='paused',version=version+1,next_at=NULL,updated_at=? WHERE id=?",
                         (now, run["task_id"]))
        else:
            conn.execute("UPDATE tasks SET next_at=?,updated_at=? WHERE id=?",
                         (_next_poll(task_view(row), now, release_at), now, run["task_id"]))
    if state == "succeeded":
        refresh.submit(conn, "instances", run["project_id"], [run["project_id"]])


def _complete(runner: "TaskRunner", run: dict, state: str, reason: str, result: dict | None = None, **options) -> None:
    with storage.connect(runner.store.path) as conn, storage.transaction(conn):
        current = runner._current(conn, run)
        if current is not None:
            _finish(runner, conn, current, state, reason, result or {}, **options)


def blocked_by_termination(runner: "TaskRunner", conn, run: dict, result: dict) -> None:
    _finish(runner, conn, run, "manual_review" if run["phase"] else "failed", "实例有待完成的释放操作", result,
            phase=run["phase"], pause=True)


def _retry(runner: "TaskRunner", run: dict, reason: str, deadline: int, *, delay: int = 5) -> None:
    now = runner.store.now()
    phase = run["phase"]
    if run["result"].get("instance_recheck_pending") or now >= deadline:
        _complete(runner, run, "manual_review" if phase else "missed", reason, phase=phase, pause=True)
    else:
        runner._transition(run, "reconciling" if phase else "waiting", reason, phase=phase,
                           next_check=min(now + delay, deadline))


def _submit(runner: "TaskRunner", run: dict, target: dict, result: dict, *, start: bool) -> None:
    action, phase = ("start", VERIFY_START) if start else ("stop", VERIFY_STOP)
    claim = runner._claim(run, action, result, phase)
    if claim is None:
        return
    claimed, operation_id = claim
    now = runner.store.now()
    retry_phase = None if start else WAIT_STOP
    with storage.connect(runner.store.path) as conn:
        latest = runner._current(conn, claimed)
        paused = runner.read_only or storage.get_settings(conn)["restore_gate"]
    if latest is None:
        return
    deadline = run["deadline_at"] if start else result["keepalive_stop_due_at"] + STOP_GRACE_SECONDS
    if paused or now > deadline or (start and latest["stopped"]):
        runner._operation_result(claimed, operation_id, "not_dispatched", "reconciling",
                                 "发送前重新核对保活条件", {}, retry_phase, check_at=now)
        return
    details = {} if start else {"keepalive_stop_requested_at": now}
    try:
        if start:
            runner.cloud.start_without_gpu(target, result["without_gpu_spec"])
        else:
            runner.cloud.stop(target)
    except CloudError as error:
        details |= {"cloud_code": error.code, "cloud_request_id": error.request_id}
        if error.uncertain:
            runner._operation_result(claimed, operation_id, "reserved", "reconciling", str(error), details, phase,
                                     check_at=runner.store.now() + 5)
        elif error.retryable or error.code == "InstanceOperationInProgress":
            delay = 60 if error.code == "429" else 15
            runner._operation_result(claimed, operation_id, "rejected", "reconciling", str(error), details, retry_phase,
                                     check_at=min(runner.store.now() + delay, deadline + int(start)))
        else:
            with storage.connect(runner.store.path) as conn, storage.transaction(conn):
                current = runner._current(conn, claimed)
                if current is None:
                    return
                conn.execute("UPDATE task_operations SET state='rejected',request_id=?,cloud_code=?,updated_at=? WHERE id=?",
                             (error.request_id, error.code, runner.store.now(), operation_id))
                _finish(runner, conn, current, "failed" if start else "manual_review", str(error), details,
                        phase=None if start else WAIT_STOP, pause=True)
        return
    details |= {"cloud_code": None, "cloud_request_id": getattr(runner.cloud, "last_request_id", None)}
    runner._operation_result(claimed, operation_id, "accepted", "reconciling", "云端已受理，等待回读",
                             details, phase, check_at=runner.store.now())


def advance(runner: "TaskRunner", run: dict) -> None:
    phase = run["phase"]
    now = runner.store.now()
    op = runner._last_operation(run) if phase in {VERIFY_START, VERIFY_STOP} else None
    if phase == WAIT_STOP:
        deadline = run["result"]["keepalive_stop_due_at"] + STOP_GRACE_SECONDS
    elif op is not None:
        deadline = op["created_at"] + READBACK_SECONDS
    else:
        deadline = run["deadline_at"]
        if run["stopped"]:
            _complete(runner, run, "canceled", "任务已停止后续尝试")
            return
        if now > deadline:
            _complete(runner, run, "missed", "距离回收不足 2 分钟，已错过本轮保活", pause=True)
            return
    if runner.cloud is None:
        _retry(runner, run, "等待配置优云智算凭据以核对保活", deadline, delay=30)
        return
    try:
        target = runner._target(run)
    except CloudError as error:
        _retry(runner, run, str(error), deadline, delay=60 if error.code == "429" else 5)
        return
    if phase is None:
        _start_round(runner, run, target)
    elif phase == VERIFY_START:
        _verify_start(runner, run, target, op, deadline)
    else:
        _finish_stop(runner, run, target, deadline, op)


def _start_round(runner: "TaskRunner", run: dict, target: dict | None) -> None:
    if problem := _instance_problem(target):
        _complete(runner, run, "failed", problem, pause=True)
        return
    release_at = _release_at(target)
    if target["state"] != "Stopped" or release_at != run["snapshot"]["release_time_before"]:
        _complete(runner, run, "canceled", "实例状态或回收时间已变化，重新计算触发时间",
                  release_at=release_at if target["state"] == "Stopped" else None)
        return
    if runner._writes_disabled():
        _retry(runner, run, "云端写操作暂停，等待保活开机", run["deadline_at"])
        return
    try:
        spec = run["snapshot"]["config"]["without_gpu_spec"]
        with storage.connect(runner.store.path) as conn:
            profile = cardless.require_profile(conn, target, spec)
    except ValueError as error:
        _complete(runner, run, "failed", str(error), pause=True)
        return
    _submit(runner, run, target, run["result"] | {
        "boot_mode": "without_gpu", "without_gpu_spec": spec, "previous_start_time": target.get("start_time"),
        "expected_cpu": profile["cpu"], "expected_memory_gb": profile["memory_gb"],
    }, start=True)


def _verify_start(runner: "TaskRunner", run: dict, target: dict | None, op: dict, deadline: int) -> None:
    now = runner.store.now()
    data = op["data"]
    boot_at = target.get("start_time") if target else None
    previous = data.get("previous_start_time")
    new_boot = (type(boot_at) is int and op["created_at"] <= boot_at <= now
                and (type(previous) is not int or boot_at > previous))
    if target and target["state"] == "Running" and new_boot:
        expected = (data["expected_cpu"], data["expected_memory_gb"])
        if (op["state"] != "accepted" or target.get("gpu_mode") != "without_gpu"
                or (target.get("cpu"), target.get("memory_gb")) != expected):
            _complete(runner, run, "manual_review", "无法确认本轮无卡开机归属，请核对当前运行",
                      phase=VERIFY_START, pause=True)
            return
        due = boot_at + KEEPALIVE_DURATION
        result = {"keepalive_started_at": boot_at, "keepalive_stop_due_at": due}
        if run["result"].get("keepalive_restored"):
            _complete(runner, run, "manual_review", "已读到恢复前的无卡运行，请核对实例并关机",
                      result, phase=WAIT_STOP, pause=True)
            return
        if run["result"].get("instance_recheck_pending"):
            result |= {"instance_recheck_pending": False, "instance_review": {
                "checked_at": now, "detail": "已核实本轮无卡开机",
            }}
        runner._transition(run, "reconciling", "已确认无卡启动，等待 60 秒关机", result, phase=WAIT_STOP,
                           next_check=max(now, due))
        return
    if target and target["state"] == "Stopped" and (_release_at(target) or 0) > run["snapshot"]["release_time_before"]:
        _complete(runner, run, "missed", "实例已由其他操作刷新回收时间，本轮未取得开机证据",
                  {"release_time_after": _release_at(target)}, release_at=_release_at(target))
        return
    _retry(runner, run, "等待核实本轮无卡开机", deadline)


def _finish_stop(runner: "TaskRunner", run: dict, target: dict | None, deadline: int, op: dict | None) -> None:
    now = runner.store.now()
    result = run["result"]
    phase = run["phase"]
    if target and type(target.get("start_time")) is int and target["start_time"] > result["keepalive_started_at"]:
        _complete(runner, run, "missed", "实例已进入另一次运行，本轮自动关机已结束",
                  release_at=_release_at(target) if target["state"] == "Stopped" else None)
        return
    if target and target["state"] == "Stopped":
        stopped_at, release_at = target.get("stop_time"), _release_at(target)
        if (type(stopped_at) is int and result["keepalive_started_at"] <= stopped_at <= now
                and release_at is not None and release_at > run["snapshot"]["release_time_before"]):
            confirmed = op is not None and stopped_at >= max(
                op["created_at"], result.get("keepalive_stop_requested_at", 0),
            )
            _complete(runner, run, "succeeded" if confirmed else "missed",
                      "已确认关机且平台回收时间已延后" if confirmed else "已回读到实例关机和新回收时间，本轮关机未确认",
                      {"actual_stop_at": stopped_at, "release_time_after": release_at}, release_at=release_at)
            return
        _retry(runner, run, "已读到关机，等待平台返回本轮关机时间和更新后的回收时间", deadline)
        return
    if (phase == WAIT_STOP and target and target["state"] == "Running" and target.get("gpu_mode") == "without_gpu"
            and target.get("start_time") == result["keepalive_started_at"]
            and now >= result["keepalive_stop_due_at"] and now < deadline
            and not (result.get("keepalive_restored") or result.get("instance_recheck_pending"))
            and not runner._writes_disabled()):
        _submit(runner, run, target, result, start=False)
        return
    _retry(runner, run, "等待核实本轮关机与回收时间", deadline)
