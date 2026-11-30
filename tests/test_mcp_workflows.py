import asyncio
import json

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from gpu_console import storage
from gpu_console.application.tasks import TaskStore, insert_run
from gpu_console.config import Config
from gpu_console.mcp import auth, common
from gpu_console.mcp.server import create_mcp_app
from gpu_console.storage import instance_history, refresh
from gpu_console.worker.tasks import TaskRunner


def configuration(tmp_path):
    return Config(tmp_path / "data", tmp_path / "secrets", tmp_path / "static", False, False,
                  mcp_bind_ip="127.0.0.1", mcp_bind_port=18081)


def test_mcp_receipt_is_atomic_with_nested_store_and_consumed_preview(tmp_path):
    config = configuration(tmp_path)
    storage.initialize(config.db)
    with storage.connect(config.db) as conn, storage.transaction(conn):
        token = auth.issue(conn, name="Test client", manage=True, ssh=True, days=None)["token"]
    principal = auth.authenticate(config.db, token)
    context = auth.current_principal.set(principal)
    try:
        preview = common.issue_preview(config, "schedule", {"project_id": "fixture", "name": "example"})
        payload = {"preview_id": preview}

        def create(conn):
            data = common.read_preview(conn, "schedule", preview)
            return TaskStore(config.db).create_task(data | {
                "kind": "inspection", "config": {}, "schedule": {"type": "once", "at": storage.now() + 600},
            })

        def fail(conn):
            create(conn)
            raise ValueError("failed after nested task write")

        with pytest.raises(ValueError, match="failed after nested"):
            common.mutate(config, "schedule", "submission", payload, fail)
        assert TaskStore(config.db).list_tasks("fixture") == []
        stored = common.mutate(config, "schedule", "submission", payload, create)
        assert common.mutate(config, "schedule", "submission", payload, fail) == stored
        with pytest.raises(ValueError, match="request_id"):
            common.mutate(config, "schedule", "submission", {"preview_id": "other"}, create)
        with pytest.raises(ValueError, match="已使用或已过期"):
            common.mutate(config, "schedule", "second-attempt", payload, create)
        with storage.connect(config.db) as conn, storage.transaction(conn):
            replacement = auth.issue(
                conn, name="Test client", manage=True, ssh=True, days=None, key_id=principal.key_id,
            )["token"]
        with pytest.raises(ValueError, match="令牌已失效"):
            common.mutate(config, "schedule", "submission", payload, fail)
    finally:
        auth.current_principal.reset(context)
    new_context = auth.current_principal.set(auth.authenticate(config.db, replacement))
    try:
        assert common.mutate(config, "schedule", "submission", payload, fail) == stored
    finally:
        auth.current_principal.reset(new_context)


def test_real_mcp_client_discovers_tools_and_queries_scoped_project_and_operation(tmp_path):
    config = configuration(tmp_path)
    app = create_mcp_app(config)

    async def exercise():
        async with app.router.lifespan_context(app):
            now = storage.now()
            projects = [{"id": "first", "name": "First"}, {"id": "other", "name": "Other"}]
            instance = {"id": "test-node", "name": "Test", "state": "Stopped", "project_id": "first",
                        "region": "fixture-region", "zone": "fixture-zone", "gpu": 2, "instance_type": "UHost",
                        "charge_type": "Postpay", "ssh": {"password": "hidden-password"},
                        "software_links": [{"url": "https://example.invalid/private-token"}]}
            with storage.connect(config.db) as conn, storage.transaction(conn):
                token = auth.issue(conn, name="Test client", manage=True, ssh=True, days=None)["token"]
                conn.executemany("INSERT INTO snapshots VALUES (?,?,?,?,NULL)", [
                    ("projects", "", json.dumps(projects), now),
                    ("instances", "first", json.dumps([instance]), now),
                    ("instances", "other", "[]", now),
                ])
                conn.execute("INSERT INTO metrics VALUES (?,?,?,?,?,?)",
                             ("first", "test-node", "cloudwatch_gpu_util", "GPU 0", now, 0))

            url = f"http://{config.mcp_bind_ip}:{config.mcp_bind_port}"
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                          headers={"Authorization": f"Bearer {token}"}) as client:
                health = await client.get(url + "/healthz")
                assert health.json() == {"status": "ok"}
                async with streamable_http_client(url + "/mcp", http_client=client) as streams:
                    async with ClientSession(*streams) as session:
                        assert (await session.initialize()).server_info.name == "gpu_console_mcp"
                        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                        assert {"gpu_list_projects", "gpu_get_instance", "gpu_create_instance", "gpu_prepare_instance_release",
                                "gpu_delete_task", "gpu_delete_rule", "gpu_update_template", "gpu_delete_watch",
                                "gpu_update_notification_settings", "gpu_review_shutdown_run"} <= tools.keys()
                        assert "pattern" in tools["gpu_start_instance"].input_schema["properties"]["request_id"]
                        assert "catalog_spec_id" in tools["gpu_create_watch"].input_schema["$defs"]["WatchDefinition"]["required"]
                        assert "run_id" in tools["gpu_trigger_task"].output_schema["required"]
                        assert "outcomes" in tools["gpu_get_refresh"].output_schema["required"]

                        async def call(name, **arguments):
                            result = await session.call_tool(name, arguments=arguments)
                            assert not result.is_error, result.content
                            assert result.structured_content is not None
                            return result.structured_content

                        page = await call("gpu_list_projects", limit=1)
                        assert page["count"] == 1 and page["next_offset"] == 1
                        view = await call("gpu_get_instance", project_id="first", instance_id="test-node")
                        assert view["instance"]["gpu"] == 2
                        assert "shutdown_cleanup_pending" not in view
                        assert "hidden-password" not in str(view) and "private-token" not in str(view)
                        wrong = await session.call_tool("gpu_get_instance", {"project_id": "other", "instance_id": "test-node"})
                        assert wrong.is_error
                        assert "找不到" in wrong.content[0].text
                        metric = await call("gpu_get_metrics", project_id="first", instance_id="test-node")
                        assert metric["items"][0]["value"] == 0
                        queued_refresh = await call("gpu_refresh_data", kind="instances", project_id="first", request_id="sync-first")
                        assert queued_refresh["queued"] is True
                        status = await call("gpu_get_refresh", refresh_id=queued_refresh["id"], project_id="first")
                        assert status["state"] == "queued" and status["outcomes"] == [
                            {"scope": "first", "finished_at": None, "error": None},
                        ]
                        refused = await session.call_tool("gpu_get_refresh", {"refresh_id": queued_refresh["id"], "project_id": "other"})
                        assert refused.is_error
                        with storage.connect(config.db) as conn, storage.transaction(conn):
                            storage_refresh = refresh.submit(conn, "storage", "first", ["first"])
                        status = await call("gpu_get_refresh", refresh_id=storage_refresh, project_id="first")
                        assert status["kind"] == "storage" and status["state"] == "queued"
                        params = {"project_id": "first", "instance_id": "test-node", "request_id": "start-idempotent"}
                        invalid = await session.call_tool("gpu_start_instance", params | {"request_id": "with space"})
                        assert invalid.is_error and "request_id" in invalid.content[0].text
                        queued = await call("gpu_start_instance", **params)
                        assert await call("gpu_start_instance", **params) == queued
                        run_id = queued["run_id"]
                        active = await call("gpu_get_run", project_id="first", run_id=run_id)
                        assert active["state"] == "queued"
                        assert active["business"]["status"] == "in_progress"
                        canceled = await call("gpu_cancel_run", project_id="first", run_id=run_id, request_id="cancel-once")
                        assert canceled["state"] == "canceled"
                        with storage.connect(config.db) as conn, storage.transaction(conn):
                            storage.set_settings(conn, {"restore_gate": True})
                        blocked = await session.call_tool("gpu_start_instance", params | {"request_id": "blocked"})
                        assert blocked.is_error
                        assert "恢复核对" in blocked.content[0].text
                        runs = await call("gpu_list_runs", project_id="first")
                        assert [item["id"] for item in runs["items"]] == [run_id]

                        with storage.connect(config.db) as conn, storage.transaction(conn):
                            stock = insert_run(conn, {
                                "kind": "stock", "name": "库存检查", "project_id": "first", "config": {},
                                "window_seconds": 300,
                            }, now, now, state="succeeded")
                            stock_evidence = {"catalog_spec_id": "a" * 64, "checked_at": now}
                            conn.execute("UPDATE task_runs SET result=? WHERE id=?",
                                         (json.dumps(stock_evidence), stock["id"]))
                            instance_history.save(conn, instance, "released", now, run_id)
                        stock_view = await call("gpu_get_run", project_id="first", run_id=stock["id"])
                        assert stock_view["result"] == stock_evidence
                        active_instances = await call("gpu_list_instances", project_id="first")
                        assert active_instances["items"] == []
                        archived = await call("gpu_list_instances", project_id="first", view="archived")
                        assert [item["id"] for item in archived["items"]] == ["test-node"]
                        assert archived["items"][0]["archive_status"] == "released"
                        with storage.connect(config.db) as conn, storage.transaction(conn):
                            conn.execute("UPDATE snapshots SET data='[]' WHERE kind='instances' AND scope='first'")
                        view = await call("gpu_get_instance", project_id="first", instance_id="test-node")
                        assert view["instance"]["release_run_id"] == run_id and view["instance"]["state"] == "Released"
                        assert "hidden-password" not in str(view) and "private-token" not in str(view)
                        metric = await call("gpu_get_metrics", project_id="first", instance_id="test-node")
                        assert metric["items"][0]["value"] == 0
                        other_archive = await call("gpu_list_instances", project_id="other", view="archived")
                        assert other_archive["items"] == []

    asyncio.run(exercise())


def test_mcp_shutdown_review_reports_worker_evidence_and_checks_scope(tmp_path, monkeypatch):
    config = configuration(tmp_path)
    app = create_mcp_app(config)

    async def exercise():
        async with app.router.lifespan_context(app):
            now = storage.now()
            monkeypatch.setattr(TaskStore, "now", lambda _store: now)
            location = {"region": "fixture-region", "zone": "fixture-zone"}
            original = now + 900
            observed = now + 1200
            instance = location | {"id": "test-node", "project_id": "first", "state": "Running",
                                   "scheduler_status": "known", "scheduler_stop_time": observed}

            class Cloud:
                def instances(self, project_id, zones):
                    assert project_id == "first" and zones == [location]
                    return [instance]

            runner = TaskRunner(TaskStore(config.db), Cloud(), read_only=True)
            with storage.connect(config.db) as conn, storage.transaction(conn):
                manager = auth.issue(conn, name="Manager", manage=True, ssh=False, days=None)["token"]
                viewer = auth.issue(conn, name="Viewer", manage=False, ssh=False, days=None)["token"]
                snapshot = {"name": "预约开机", "project_id": "first", "channels": ["site"], "window_seconds": 1800}
                parent = insert_run(conn, snapshot | {"kind": "start", "config": {}}, now, now, state="succeeded")
                run = insert_run(conn, snapshot | {"kind": "shutdown", "config": location | {
                    "instance_id": "test-node", "parent_run_id": parent["id"], "shutdown_at": original,
                }}, original, now, state="manual_review")
                conn.execute("UPDATE task_runs SET result=? WHERE id=?", (
                    json.dumps({"shutdown_run_id": run["id"], "shutdown_confirmation": "unconfirmed"}), parent["id"],
                ))
                storage.set_settings(conn, {"restore_gate": True})
            args = {"project_id": "first", "run_id": run["id"]}
            url = f"http://{config.mcp_bind_ip}:{config.mcp_bind_port}/mcp"
            for token in (viewer, manager):
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                              headers={"Authorization": f"Bearer {token}"}) as client:
                    async with streamable_http_client(url, http_client=client) as streams:
                        async with ClientSession(*streams) as session:
                            await session.initialize()
                            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                            statuses = tools["gpu_get_run"].output_schema["$defs"]["RunBusiness"]["properties"]["status"]
                            assert "needs_attention" in statuses["enum"]
                            if token == viewer:
                                assert "gpu_review_shutdown_run" not in tools
                                refused = await session.call_tool("gpu_review_shutdown_run", args | {"request_id": "viewer"})
                                assert refused.is_error
                                continue

                            async def call(name, arguments):
                                result = await session.call_tool(name, arguments)
                                assert not result.is_error, result.content
                                return result.structured_content

                            tool = "gpu_review_shutdown_run"
                            wrong = await session.call_tool(tool, args | {"project_id": "other", "request_id": "wrong"})
                            assert wrong.is_error and "此项目" in wrong.content[0].text
                            parent_view = await call("gpu_get_run", args | {"run_id": parent["id"]})
                            assert parent_view["shutdown_followup_id"] == run["id"]
                            assert parent_view["business"]["destination"]["run_id"] == run["id"]
                            before = await call("gpu_get_run", args)
                            assert before["shutdown_reviewable"] and before["business"]["status"] == "needs_attention"

                            receipt_args = args | {"request_id": "inspect"}
                            queued = await call(tool, receipt_args)
                            assert queued["phase"] == "review_shutdown" and queued["business"]["status"] == "in_progress"
                            assert await call(tool, receipt_args) == queued
                            assert runner.tick() == 1
                            checked = await call("gpu_get_run", args)
                            evidence = checked["result"]["shutdown_review"]
                            assert evidence["outcome"] == "different" and evidence["cloud_shutdown_at"] == observed
                            assert evidence["resolved"] is False
                            invalid = await session.call_tool(tool, args | {"request_id": "bad-time", "keep_stop_at": original})
                            assert invalid.is_error
                            await call(tool, args | {"request_id": "keep", "keep_stop_at": observed})
                            assert runner.tick() == 1
                            final = await call("gpu_get_run", args)
                            assert final["state"] == before["state"] == "manual_review"
                            assert final["business"]["status"] == "resolved" and not final["shutdown_reviewable"]
                            assert final["result"]["shutdown_review"]["outcome"] == "kept"
                            assert final["recent_operations"] == []
                            assert (await call("gpu_list_runs", {"project_id": "first", "attention": True}))["items"] == []

    asyncio.run(exercise())
