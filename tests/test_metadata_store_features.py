"""Real metadata-store feature acceptance (no mocked database calls).

DBCLAW_TEST_DATABASE_URL must point at an isolated dbclaw_poc_* database.
Only external SSH/AI responses are deterministic test doubles; notification
integrations execute local Python and never deliver to real recipients.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from cryptography.fernet import Fernet
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError

from backend import database
from backend.config import get_settings
from backend.models import (
    AIModel, AlertAIPolicy, AlertMessage, AlertSubscription, ChatChannelBinding,
    Datasource, DatasourceMetric, DiagnosisConclusion, DiagnosisEvent, DocCategory,
    EvalSuite, HostMetric, InspectionTrigger, IntegrationExecutionLog, Report, ScheduledTaskRun,
    Skill, SkillRating, SystemConfig, User,
)


KEY = Fernet.generate_key().decode()
WRITTEN_TABLES = set()
HTTP_CHECKS = []


class AcceptanceClient:
    def __init__(self, client, suffix, user_id):
        self.client, self.suffix, self.user_id = client, suffix, user_id

    async def request(self, method, path, *, status=200, **kwargs):
        response = await self.client.request(method, path, **kwargs)
        HTTP_CHECKS.append({"method": method, "path": path, "status": response.status_code})
        assert response.status_code == status, (method, path, response.status_code, response.text[:1200])
        return response

    async def json(self, method, path, **kwargs):
        return (await self.request(method, path, **kwargs)).json()

    async def datasource(self):
        # Use the actual create/update API, with only its external connection
        # diagnostic replaced by a deterministic endpoint response.
        return await self.json("POST", "/api/datasources", json={
            "name": f"验收-{self.suffix}", "db_type": "mysql", "host": "127.0.0.1", "port": 1,
            "username": "test", "password": "中文密码", "tags": ["生产", "Test"],
        })


@pytest_asyncio.fixture
async def store(monkeypatch):
    url = os.environ.get("DBCLAW_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set DBCLAW_TEST_DATABASE_URL to an isolated dbclaw_poc_* database")
    assert (make_url(url).database or "").startswith("dbclaw_poc_")
    original_engine, original_factory = database._engine, database._session_factory
    for name, value in {
        "DATABASE_URL": url, "DEBUG": "false", "TIMESCALE_ENABLE": "false",
        "ENCRYPTION_KEY": KEY, "PUBLIC_SHARE_SECRET_KEY": "metadata-acceptance-local-only",
        "INITIAL_ADMIN_PASSWORD": "PocLocalOnly#2026", "LOG_FILE_ENABLED": "false",
        "METRIC_RETENTION_DAYS": "0",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    database._engine = database._session_factory = None
    engine = database.get_engine()

    def track_write(conn, cursor, statement, parameters, context, executemany):
        if (context.isinsert or context.isupdate) and context.compiled is not None:
            WRITTEN_TABLES.add(context.compiled.statement.table.name)
    event.listen(engine.sync_engine, "before_cursor_execute", track_write)

    from backend.services.connection_diagnostic_service import ConnectionDiagnosticService
    monkeypatch.setattr(ConnectionDiagnosticService, "diagnose_connection_params", AsyncMock(return_value=SimpleNamespace(success=True, version="acceptance-service")))
    from backend.routers import hosts
    monkeypatch.setattr(hosts, "_get_os_version_via_ssh", AsyncMock(return_value="Test Linux"))
    from backend.services.ssh_connection_pool import get_ssh_pool
    @asynccontextmanager
    async def ssh_response(*args, **kwargs):
        yield SimpleNamespace()
    monkeypatch.setattr(get_ssh_pool(), "get_collector_connection", ssh_response)
    from backend.services.os_metrics_collector import OSMetricsCollector
    monkeypatch.setattr(OSMetricsCollector, "collect_via_ssh", AsyncMock(return_value={
        "cpu_usage": 32.5, "memory_usage": 40.25, "disk_usage": 60, "load_1min": 0.5,
    }))
    try:
        async with engine.connect() as conn:
            version = await conn.scalar(text("SELECT VERSION()"))
            if engine.dialect.name == "mysql":
                comment = await conn.scalar(text("SELECT @@version_comment"))
                assert "wodenbase" in f"{version} {comment}".lower()
        await database.init_db()
        from backend.app import create_app
        app = create_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://acceptance") as client:
            response = await client.post("/api/auth/login", json={"username": "admin", "password": "PocLocalOnly#2026"})
            assert response.status_code == 200, response.text
            yield AcceptanceClient(client, uuid4().hex[:10], response.json()["user"]["id"])
    finally:
        from backend.services import scheduled_task_scheduler, integration_scheduler
        from backend.routers.evaluation import _RUN_TASKS
        tasks = list(_RUN_TASKS.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        _RUN_TASKS.clear()
        if scheduled_task_scheduler.scheduler is not None:
            scheduled_task_scheduler.scheduler.shutdown(wait=False)
            scheduled_task_scheduler.scheduler = None
        integration_scheduler.stop_integration_scheduler()
        event.remove(engine.sync_engine, "before_cursor_execute", track_write)
        await engine.dispose()
        database._engine, database._session_factory = original_engine, original_factory
        get_settings.cache_clear()


@pytest.mark.integration
async def test_accounts_permissions_sessions_and_passwords(store):
    s = store
    user = await s.json("POST", "/api/users", json={"username": f"user_{s.suffix}", "password": "FirstLocal#2026", "display_name": "中文用户"})
    uid = user["id"]
    await s.json("PUT", f"/api/users/{uid}", json={"display_name": "更新用户", "locale": "en-US", "timezone": "UTC"})
    assert any(item["id"] == uid for item in await s.json("GET", "/api/users"))
    async with httpx.AsyncClient(transport=s.client._transport, base_url="http://acceptance") as member:
        assert (await member.post("/api/auth/login", json={"username": user["username"], "password": "FirstLocal#2026"})).status_code == 200
        assert (await member.get("/api/users")).status_code == 403
        assert (await member.put("/api/auth/me/locale", json={"locale": "zh-CN", "timezone": "Asia/Shanghai"})).status_code == 200
        await s.json("POST", f"/api/users/{uid}/reset-password", json={"new_password": "ResetLocal#2026"})
        assert (await member.get("/api/auth/me")).status_code == 401
        assert (await member.post("/api/auth/login", json={"username": user["username"], "password": "ResetLocal#2026"})).status_code == 200
        assert (await member.post("/api/auth/change-password", json={"old_password": "ResetLocal#2026", "new_password": "ChangedLocal#2026"})).status_code == 200
        await member.post("/api/auth/login", json={"username": user["username"], "password": "ChangedLocal#2026"})
        assert (await member.post("/api/auth/logout-all")).status_code == 200
        assert (await member.get("/api/auth/me")).status_code == 401
    assert await s.json("GET", f"/api/users/{uid}/login-logs")
    await s.json("POST", f"/api/users/{uid}/toggle-status")
    await s.json("DELETE", f"/api/users/{uid}")


@pytest.mark.integration
async def test_configuration_secrets_and_ai_models(store):
    s = store
    from backend.utils.encryption import decrypt_value
    config = await s.json("POST", "/api/system-configs", json={"key": f"acceptance.{s.suffix}", "value": "配置秘密", "value_type": "string", "is_encrypted": True})
    async with database.async_session() as db:
        saved = await db.get(SystemConfig, config["id"])
        assert saved.value != "配置秘密" and decrypt_value(saved.value) == "配置秘密"
    await s.json("PUT", f"/api/system-configs/{config['id']}", json={"value": "更新秘密"})
    await s.json("GET", f"/api/system-configs/{config['id']}")
    await s.json("GET", "/api/system-configs/dashboard")
    await s.json("GET", "/api/system-configs")
    model = await s.json("POST", "/api/ai-models", json={"name": f"模型-{s.suffix}", "provider": "openai", "api_key": "sk-local-test-secret", "base_url": "http://127.0.0.1:1/v1", "model_name": "local-test"})
    async with database.async_session() as db:
        saved = await db.get(AIModel, model["id"])
        assert decrypt_value(saved.api_key_encrypted) == "sk-local-test-secret"
    await s.json("PUT", f"/api/ai-models/{model['id']}", json={"name": f"更新模型-{s.suffix}", "reasoning_effort": "high"})
    await s.json("POST", f"/api/ai-models/{model['id']}/set-default")
    assert any(item["id"] == model["id"] and item["is_default"] for item in await s.json("GET", "/api/ai-models"))
    await s.json("DELETE", f"/api/ai-models/{model['id']}")
    await s.json("DELETE", f"/api/system-configs/{config['id']}")


@pytest.mark.integration
async def test_inventory_collectors_metric_queries_and_silence(store):
    s = store
    host = await s.json("POST", "/api/hosts", json={"name": f"主机-{s.suffix}", "host": "127.0.0.1", "username": "poc", "password": "主机密码"})
    await s.json("PUT", f"/api/hosts/{host['id']}", json={"name": f"主机更新-{s.suffix}"})
    hosts = await s.json("GET", "/api/hosts")
    assert any(item["id"] == host["id"] for item in hosts)
    await s.json("GET", f"/api/hosts/{host['id']}/summary")
    await s.json("GET", f"/api/hosts/{host['id']}/metrics")
    ds = await s.datasource()
    dsid = ds["id"]
    await s.json("PUT", f"/api/datasources/{dsid}", json={"host_id": host["id"], "remark": "中文备注"})
    await s.json("GET", f"/api/datasources/{dsid}")
    await s.json("GET", "/api/datasources", params={"tags": "生产", "q": s.suffix.upper()})
    instant = datetime.now(timezone.utc).replace(microsecond=123456)
    async with database.async_session() as db:
        db.add_all([DatasourceMetric(datasource_id=dsid, metric_type="db_status", collected_at=instant + timedelta(seconds=i), data={"cpu_usage": 20 + i, "qps": 100 + i, "connections_active": 3}) for i in range(3)])
        await db.commit()
    latest = await s.json("GET", "/api/datasources/latest-metrics")
    assert latest[str(dsid)]["qps"] == 102
    await s.json("GET", f"/api/metrics/{dsid}")
    await s.json("GET", f"/api/metrics/{dsid}/latest")
    await s.json("GET", f"/api/metrics/{dsid}/health")
    await s.json("POST", "/api/metrics/batch/dashboard", json={"conn_ids": [dsid]})
    await s.json("GET", "/api/instances/alert-summary")
    await s.json("GET", f"/api/instances/{dsid}/summary")
    await s.json("POST", f"/api/datasources/{dsid}/silence", json={"hours": 0.5, "reason": "元数据库验收"})
    assert (await s.json("GET", f"/api/datasources/{dsid}/silence"))["is_silenced"]
    await s.json("DELETE", f"/api/datasources/{dsid}/silence")
    from backend.services.monitoring_history_service import query_monitoring_history
    async with database.async_session() as db:
        history = await query_monitoring_history(db, datasource_id=dsid, start_time=instant - timedelta(minutes=5), end_time=instant + timedelta(minutes=5))
        assert history["datasource_metric"]["raw_point_count"] == 3
        assert history["host_metric"]["raw_point_count"] >= 1
    await s.json("DELETE", f"/api/datasources/{dsid}")
    await s.json("DELETE", f"/api/hosts/{host['id']}")


@pytest.mark.integration
async def test_metric_history_time_order_backfills_and_custom_host_range(store):
    s = store
    ds_id = (await s.datasource())["id"]
    host = await s.json("POST", "/api/hosts", json={
        "name": f"history-{s.suffix}", "host": "127.0.0.1", "username": "poc", "password": "poc",
    })
    host_id = host["id"]
    instant = datetime.now(timezone.utc).replace(microsecond=123456) - timedelta(days=2)
    async with database.async_session() as db:
        # A delayed insert, another metric type and duplicate collection times.
        for seconds, kind, value in [(0, "db_status", 1), (1, "db_status", 2),
                                      (1, "db_status", 3), (2, "other", 4), (-1, "db_status", 5)]:
            db.add(DatasourceMetric(datasource_id=ds_id, metric_type=kind, data={"qps": value},
                                    collected_at=instant + timedelta(seconds=seconds)))
            await db.flush()
        await db.execute(HostMetric.__table__.insert(), [
            {"host_id": host_id, "collected_at": instant + timedelta(seconds=i),
             "cpu_usage": 12, "data": {"disk_read_iops": i}} for i in range(1001)
        ])
        await db.commit()

    path = f"/api/metrics/{ds_id}"
    params = {"start_time": instant.astimezone(timezone(timedelta(hours=8))).isoformat(),
              "end_time": (instant + timedelta(seconds=1)).isoformat(), "metric_type": "db_status"}
    history = await s.json("GET", path, params=params)
    assert [row["data"]["qps"] for row in history] == [3, 2, 1]
    assert history[0]["id"] > history[1]["id"]
    assert history[0]["collected_at"].endswith(".123456Z")
    assert await s.json("GET", path, params={**params, "limit": 1}) == history[:1]
    assert (await s.json("GET", path, params={"limit": 1}))[0]["data"]["qps"] == 4
    assert await s.json("GET", path + "/latest") == history[0]
    dashboard = await s.json("POST", "/api/metrics/batch/dashboard", json={"conn_ids": [ds_id, -1]})
    assert dashboard[str(ds_id)]["metric"]["id"] == history[0]["id"]
    assert dashboard["-1"]["metric"] is None

    host_path = f"/api/host-detail/{host_id}/metrics"
    # Creating the host collected a current sample, outside the historical range.
    current = await s.json("GET", host_path)
    assert [float(row["cpu_usage"]) for row in current] == [32.5]
    samples = await s.json("GET", host_path, params={
        "start_time": params["start_time"], "end_time": (instant + timedelta(seconds=1000)).isoformat(),
    })
    assert [row["data"]["disk_read_iops"] for row in samples] == list(range(1, 1001))
    hosts = await s.json("GET", "/api/hosts")
    assert next(row for row in hosts if row["id"] == host_id)["cpu_usage"] == 32.5
    await s.json("DELETE", f"/api/datasources/{ds_id}")
    await s.json("DELETE", f"/api/hosts/{host_id}")


@pytest.mark.integration
async def test_skills_execution_rating_knowledge_and_exports(store):
    s = store
    skill_id = f"acceptance_{s.suffix}"
    skill = await s.json("POST", "/api/skills", json={"skill": {
        "id": skill_id, "name": f"验收技能-{s.suffix}", "version": "1.0.0", "description": "中文搜索", "category": "custom",
        "tags": ["中文"], "parameters": [{"name": "count", "type": "integer", "description": "数量", "required": False}],
        "code": "async def execute(context, params):\n    return {'中文': True, 'count': params.get('count', 7)}\n",
    }})
    await s.json("PUT", f"/api/skills/{skill_id}", json={"tags": ["中文", "updated"]})
    await s.json("GET", "/api/skills/search", params={"q": "中文搜索"})
    await s.json("GET", "/api/skills/categories")
    await s.json("GET", f"/api/skills/{skill_id}")
    exported = await s.request("GET", f"/api/skills/{skill_id}/export")
    imported_id = f"{skill_id}_import"
    imported = await s.json("POST", "/api/skills/import", files={"file": ("acceptance.yaml", exported.text.replace(skill_id, imported_id).encode(), "application/x-yaml")})
    assert imported["id"] == imported_id and imported["tags"] == ["中文", "updated"]
    await s.json("DELETE", f"/api/skills/{imported_id}")
    rating = await s.json("POST", f"/api/skills/{skill_id}/rate", json={"rating": 5, "comment": "优秀"})
    updated = await s.json("POST", f"/api/skills/{skill_id}/rate", json={"rating": 4, "comment": "更新评分"})
    assert updated["id"] == rating["id"]
    from backend.skills.executor import SkillExecutor
    from backend.skills.context import SkillContext
    async with database.async_session() as db:
        result = await SkillExecutor().execute(await db.get(Skill, skill_id), {"count": 9}, SkillContext(db=db, user_id=s.user_id, permissions=[]))
        assert result == {"中文": True, "count": 9}
    assert await s.json("GET", f"/api/skills/{skill_id}/executions")
    categories = await s.json("GET", "/api/docs/categories")
    assert categories
    async with database.async_session() as db:
        parent_id = await db.scalar(select(DocCategory.id).where(DocCategory.db_type == "mysql", DocCategory.parent_id.is_not(None)).limit(1))
        category = DocCategory(name=f"验收分类-{s.suffix}", code=f"acceptance_{s.suffix}", db_type="mysql", parent_id=parent_id)
        db.add(category)
        await db.commit()
        category_id = category.id
    doc = await s.json("POST", "/api/docs", json={"title": f"验收文档-{s.suffix}", "content": "# CPU\n数据库诊断😀。" * 10000, "category_id": category_id, "content_locale": "zh-CN", "db_types": ["mysql"]})
    await s.json("PUT", f"/api/docs/{doc['id']}", json={"title": f"更新文档-{s.suffix}", "content": "# CPU\n这是更新后的诊断文档"})
    await s.json("POST", f"/api/docs/{doc['id']}/recompile")
    await s.request("GET", f"/api/docs/{doc['id']}/export")
    await s.json("GET", f"/api/docs/categories/{category_id}/documents")
    await s.json("DELETE", f"/api/docs/{doc['id']}")
    await s.json("DELETE", f"/api/skills/{skill_id}")


@pytest.mark.integration
async def test_integrations_bots_and_scheduled_execution(store):
    s = store
    ds = await s.datasource()
    integration = await s.json("POST", "/api/integrations", json={
        "integration_id": f"acceptance_{s.suffix}", "name": "本地指标", "integration_type": "inbound_metric",
        "code": "async def fetch_metrics(context, params, datasources):\n    return [{'datasource_id': ds['id'], 'metric_name': 'cpu_usage', 'metric_value': 44.5} for ds in datasources]\n",
    })
    iid = integration["id"]
    await s.json("GET", "/api/integrations", params={"integration_type": "inbound_metric"})
    await s.json("PUT", f"/api/integrations/{iid}", json={"name": "更新指标"})
    result = await s.json("POST", f"/api/integrations/{iid}/test", json={"datasource_id": ds["id"], "params": {}})
    assert result["success"] and result["data"]["metrics"][0]["metric_value"] == 44.5
    await s.json("POST", "/api/integrations/load-builtin")
    bots = await s.json("GET", "/api/integration-bots")
    assert bots
    code = bots[0]["code"]
    await s.json("PUT", f"/api/integration-bots/{code}", json={"enabled": False, "params": {"验收": s.suffix}})
    from backend.services.dingtalk_bot_service import DingTalkBotService
    async with database.async_session() as db:
        assert not await DingTalkBotService.is_duplicate_event(db, event_id=s.suffix, message_id=None, event_type="acceptance")
        await DingTalkBotService.mark_event_processed(db, event_id=s.suffix, message_id=None, event_type="acceptance")
        await db.commit()
        assert await DingTalkBotService.is_duplicate_event(db, event_id=s.suffix, message_id=None, event_type="acceptance")
    task = await s.json("POST", "/api/scheduled-tasks", json={"name": f"任务-{s.suffix}", "enabled": False, "schedule_type": "cron", "schedule_config": {"expression": "0 0 * * *"}, "script_code": "async def run(context):\n    print('元数据库任务成功')\n    return {'中文': [True, None, 7]}\n"})
    tid = task["id"]
    await s.json("PUT", f"/api/scheduled-tasks/{tid}", json={"name": f"更新任务-{s.suffix}"})
    run = await s.json("POST", f"/api/scheduled-tasks/{tid}/run")
    assert run["status"] == "success" and run["result"] == {"中文": [True, None, 7]}
    await s.json("GET", f"/api/scheduled-task-runs/{run['id']}")
    assert await s.json("GET", f"/api/scheduled-tasks/{tid}/runs")
    await s.json("DELETE", f"/api/scheduled-tasks/{tid}")
    await s.json("DELETE", f"/api/integrations/{iid}")
    await s.json("DELETE", f"/api/datasources/{ds['id']}")


@pytest.mark.integration
async def test_alert_lifecycle_notification_delivery_and_statistics(store):
    s = store
    ds = await s.datasource()
    integration = await s.json("POST", "/api/integrations", json={
        "integration_id": f"notify_{s.suffix}", "name": "本地通知接收器", "integration_type": "outbound_notification",
        "code": "async def send_notification(context, params, payload):\n    return {'success': True, 'message': '本地接收成功', 'data': {'title': payload['title']}}\n",
    })
    subscription = await s.json("POST", "/api/alerts/subscriptions", json={
        "datasource_ids": [ds["id"]], "locale": "en-US", "timezone": "UTC",
        "integration_targets": [{"target_id": s.suffix, "integration_id": integration["id"], "name": "本地验收", "params": {}}],
    })
    from backend.services.alert_service import AlertService
    from backend.services.notification_dispatcher import _send_via_integration, _send_recovery_via_integration
    from backend.services.alert_statistics_service import query_alert_statistics
    async with database.async_session() as db:
        alert = await AlertService.create_alert(db, datasource_id=ds["id"], alert_type="threshold_violation", severity="high", metric_name="cpu_usage", metric_value=95, threshold_value=80)
        aid, eid = alert.id, alert.event_id
        sub = await db.get(AlertSubscription, subscription["id"])
        deliveries = await _send_via_integration(db, alert, sub)
        assert deliveries and deliveries[0].status == "sent"
        assert deliveries[0].rendered_locale == "en-US"
        assert await db.scalar(select(func.count()).select_from(IntegrationExecutionLog).where(IntegrationExecutionLog.integration_id == integration["id"])) == 1
    await s.json("GET", "/api/alerts", params={"datasource_id": ds["id"]})
    await s.json("GET", "/api/alerts/events", params={"datasource_id": ds["id"]})
    await s.json("GET", f"/api/alerts/{aid}")
    await s.json("GET", f"/api/alerts/{aid}/context")
    await s.json("GET", f"/api/alerts/events/{eid}/alerts")
    await s.json("GET", f"/api/alerts/events/{eid}/context")
    await s.json("POST", f"/api/alerts/events/{eid}/acknowledge", json={})
    await s.json("POST", f"/api/alerts/{aid}/resolve")
    async with database.async_session() as db:
        alert = await db.get(AlertMessage, aid)
        sub = await db.get(AlertSubscription, subscription["id"])
        recovery = await _send_recovery_via_integration(db, alert, sub)
        assert recovery and recovery[0].status == "sent"
        for scope in ("alerts", "events"):
            stats = await query_alert_statistics(db, scope=scope, datasource_ids=[ds["id"]])
            assert stats["success"] and stats["overview"]["total"] >= 1
    from backend.services.public_share_service import PublicShareService
    token = PublicShareService.create_alert_share_token(aid, 60)
    await s.json("GET", f"/api/alerts/public/{aid}", params={"token": token})
    await s.request("GET", f"/api/alerts/public/{aid}/page", params={"token": token})
    await s.json("PUT", f"/api/alerts/subscriptions/{subscription['id']}", json={"enabled": False})
    await s.json("GET", "/api/alerts/subscriptions/list")
    await s.json("DELETE", f"/api/alerts/subscriptions/{subscription['id']}")
    await s.json("DELETE", f"/api/integrations/{integration['id']}")
    await s.json("DELETE", f"/api/datasources/{ds['id']}")


@pytest.mark.integration
async def test_ai_policy_preview_runtime_and_baseline_profiles(store, monkeypatch):
    s = store
    ds = await s.datasource()
    from backend.services import alert_ai_service as ai
    from backend.services.baseline_service import rebuild_baseline_profiles_for_datasource
    model = await s.json("POST", "/api/ai-models", json={"name": f"AI判警-{s.suffix}", "provider": "openai", "api_key": "sk-local-only", "base_url": "http://127.0.0.1:1/v1", "model_name": "local"})
    # Keep model selection and credential reads real; replace the model client
    # and its text response, the external boundary, only.
    monkeypatch.setattr(ai, "get_ai_client", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr(ai, "request_text_response_with_usage", AsyncMock(return_value=(json.dumps({"decision": "alert", "severity": "high", "confidence": 0.95, "reason": "CPU 高负载", "evidence": ["CPU=95%"], "trigger_inspection": False}), {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18})))
    # The former /api/alert-ai router is intentionally not mounted by the app;
    # current UI uses unified alert templates. Exercise its policy storage via
    # the real compilation/evaluation services without exposing legacy routes.
    async with database.async_session() as db:
        policy = AlertAIPolicy(name=f"CPU-{s.suffix}", rule_text="CPU 使用率 > 80% 持续 60 秒，触发高等级告警；CPU <= 70% 持续 120 秒恢复", model_id=model["id"])
        await ai.compile_alert_ai_policy(policy, db)
        db.add(policy)
        await db.commit()
        pid = policy.id
        policy.description = "中文策略说明"
        await db.commit()
    instant = datetime.now(timezone.utc)
    async with database.async_session() as db:
        db.add_all([DatasourceMetric(datasource_id=ds["id"], metric_type="db_status", data={"cpu_usage": 90 + i}, collected_at=instant - timedelta(minutes=6 - i)) for i in range(6)])
        await db.commit()
        binding = await ai.resolve_alert_ai_policy_binding(db, ai_policy_source="template", ai_policy_text=None, ai_policy_id=pid, alert_ai_model_id=model["id"])
        state = await ai.get_or_create_runtime_state(db, ds["id"], binding)
        loaded_ds = await db.get(Datasource, ds["id"])
        summary = await ai.build_alert_ai_feature_summary(db, loaded_ds, binding.rule_text, {"cpu_usage": 95}, instant)
        judge, log = await ai.evaluate_alert_ai_policy(db, loaded_ds, binding, summary, state)
        assert judge.decision == "alert" and log.total_tokens == 18
        state.samples_seen, state.ai_evaluations = 2, 1
        await ai.apply_alert_ai_result(db, loaded_ds, binding, state, judge, evaluation_log=log)
        await ai.apply_alert_ai_result(db, loaded_ds, binding, state, judge, evaluation_log=log)
        await db.commit()
        assert state.is_active and state.alert_id
        # Persist recovery and verify timestamp/state/JSON updates, too.
        judge.decision = "recover"
        state.cooldown_until = None
        await ai.apply_alert_ai_result(db, loaded_ds, binding, state, judge)
        await ai.apply_alert_ai_result(db, loaded_ds, binding, state, judge)
        await db.commit()
        assert not state.is_active
        profiles = await rebuild_baseline_profiles_for_datasource(db, ds["id"], {"enabled": True, "min_samples": 6})
        await db.commit()
        assert profiles["profiles_upserted"] >= 1
    from backend.routers.alert_ai import get_alert_ai_stats, list_alert_ai_evaluations, evaluate_alert_ai_preview
    from backend.schemas.alert_ai import AlertAIPreviewRequest
    async with database.async_session() as db:
        stats = await get_alert_ai_stats(datasource_id=ds["id"], policy_id=None, db=db)
        assert stats.ai_evaluations == 1
        logs = await list_alert_ai_evaluations(datasource_id=ds["id"], policy_id=None, mode=None, decision=None, status=None, keyword=None, limit=50, offset=0, db=db)
        assert logs
        preview = await evaluate_alert_ai_preview(AlertAIPreviewRequest(datasource_id=ds["id"], ai_policy_source="template", ai_policy_id=pid, alert_ai_model_id=model["id"], max_samples=2), db=db)
        assert preview.sample_count == 2
    template = await s.json("POST", "/api/inspections/templates", json={"name": f"模板-{s.suffix}", "template_config": {"alert_engine_mode": "threshold", "threshold_rules": {"cpu_usage": {"threshold": 80}}}})
    await s.json("PUT", f"/api/inspections/templates/{template['id']}", json={"name": f"模板更新-{s.suffix}", "template_config": {"alert_engine_mode": "threshold"}})
    config = {"enabled": False, "schedule_interval": 3600, "use_ai_analysis": False, "alert_template_id": template["id"], "baseline_config": {"enabled": True, "min_samples": 6}}
    await s.json("POST", f"/api/inspections/config/{ds['id']}", json=config)
    await s.json("PUT", f"/api/inspections/config/{ds['id']}", json=config)
    await s.json("GET", f"/api/inspections/baseline/{ds['id']}")
    await s.json("POST", f"/api/inspections/baseline/{ds['id']}/rebuild")
    await s.json("POST", f"/api/inspections/templates/{template['id']}/toggle", json={"enabled": False})
    await s.json("DELETE", f"/api/ai-models/{model['id']}")
    await s.json("DELETE", f"/api/datasources/{ds['id']}")


@pytest.mark.integration
async def test_chat_stream_events_conclusion_and_approval_persistence(store, monkeypatch, tmp_path):
    s = store
    from backend.services import chat_orchestration_service as chat
    session = await s.json("POST", "/api/chat/sessions", json={"title": "New Session", "skill_authorizations": {"knowledge_retrieval": True}})
    sid = session["id"]
    from backend.utils.attachment_handler import AttachmentHandler
    monkeypatch.setattr(AttachmentHandler, "UPLOAD_DIR", tmp_path / "attachments")
    attachment = await s.json("POST", f"/api/chat/sessions/{sid}/upload", files={"file": ("验收.txt", "中文附件😀".encode(), "text/plain")})
    async def stream(*args, **kwargs):
        yield {"type": "plan_created", "plan": [{"id": "one", "title": "检查 CPU"}]}
        yield {"type": "tool_call", "tool_name": "get_current_time", "tool_args": {}, "tool_call_id": "call-1"}
        yield {"type": "tool_result", "tool_name": "get_current_time", "result": {"中文": True}, "tool_call_id": "call-1", "execution_time_ms": 1}
        yield {"type": "content", "content": "## 诊断结论\nCPU 正常。\n## 关键证据\n- CPU=32%。\n## 建议动作\n- 持续观察。"}
        yield {"type": "usage", "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}}
        yield {"type": "done"}
    monkeypatch.setattr(chat, "run_conversation_with_skills", stream)
    async with database.async_session() as db:
        prepared = await chat.prepare_user_turn(db, session_id=sid, user_id=s.user_id, user_message="检查 CPU 中文", content_locale="zh-CN", attachments=[attachment])
        response, usage, paused = await chat.process_stream_events(db, session_id=sid, user_id=s.user_id, messages=prepared[0], datasource_id=None, model_id=None, kb_ids=None, knowledge_context=prepared[5], skill_authorizations=prepared[6], pending_approvals={}, run_id=s.suffix)
        assert "CPU 正常" in response and usage["total_tokens"] == 18 and not paused
        assert await db.scalar(select(func.count()).select_from(DiagnosisEvent).where(DiagnosisEvent.session_id == sid)) >= 2
        assert await db.scalar(select(func.count()).select_from(DiagnosisConclusion).where(DiagnosisConclusion.session_id == sid)) == 1
    messages = await s.json("GET", f"/api/chat/sessions/{sid}/messages")
    assert {m["role"] for m in messages} >= {"user", "assistant", "tool_call", "tool_result"}
    assert next(m for m in messages if m["role"] == "user")["attachments"][0]["filename"] == "验收.txt"
    await s.json("GET", f"/api/chat/sessions/{sid}/insights")
    assert any(item["id"] == sid for item in await s.json("GET", "/api/chat/sessions"))
    async def approval_stream(*args, **kwargs):
        yield {"type": "content", "content": "等待用户确认"}
        yield {"type": "approval_request", "approval_id": s.suffix, "tool_name": "execute_any_sql", "tool_args": {"sql": "SELECT 1"}, "tool_call_id": "call-approval", "risk_level": "high", "risk_reason": "测试审批"}
    monkeypatch.setattr(chat, "run_conversation_with_skills", approval_stream)
    async with database.async_session() as db:
        _, _, paused = await chat.process_stream_events(db, session_id=sid, user_id=s.user_id, messages=[], datasource_id=None, model_id=None, kb_ids=None, knowledge_context=None, skill_authorizations={}, pending_approvals={}, run_id=f"approval-{s.suffix}")
        assert paused
    # Deliberately use a fresh store/session: approval must reload from the DB.
    async with database.async_session() as db:
        resolved = await chat.resolve_pending_approval(db, session_id=sid, approval_id=s.suffix, action="rejected", comment="本地验收拒绝", user_id=s.user_id, pending_approvals={})
        assert resolved
        binding = ChatChannelBinding(channel_type="acceptance", external_chat_id=s.suffix, external_user_id="alice", session_id=sid)
        db.add(binding)
        await db.commit()
    await s.json("DELETE", f"/api/chat/sessions/{sid}/messages")
    assert await s.json("GET", f"/api/chat/sessions/{sid}/messages") == []
    await s.json("DELETE", f"/api/chat/sessions/{sid}")


@pytest.mark.integration
async def test_evaluation_run_result_replay_and_cleanup(store, monkeypatch):
    s = store
    from backend.evaluation import runner
    from backend.routers.evaluation import _RUN_TASKS
    async def stream(*args, **kwargs):
        yield {"type": "content", "content": "数据库 CPU 高。建议检查慢 SQL 并创建合适索引。"}
        yield {"type": "usage", "usage": {"input_tokens": 5, "output_tokens": 7}}
        yield {"type": "done"}
    monkeypatch.setattr(runner, "run_conversation_with_skills", stream)
    cases = await s.json("GET", "/api/eval/cases")
    case_id = cases[0]["id"]
    await s.json("GET", f"/api/eval/cases/{case_id}")
    suites = await s.json("GET", "/api/eval/suites")
    assert suites
    await s.json("GET", f"/api/eval/suites/{suites[0]['id']}")
    async with database.async_session() as db:
        suite = EvalSuite(name=f"验收评测集-{s.suffix}", case_ids=[case_id])
        db.add(suite)
        await db.commit()
        suite_id = suite.id
    await s.json("GET", f"/api/eval/suites/{suite_id}")
    run = await s.json("POST", "/api/eval/runs", json={"suite_id": suite_id})
    task = _RUN_TASKS.get(run["id"])
    if task:
        await asyncio.wait_for(asyncio.shield(task), timeout=30)
    run = await s.json("GET", f"/api/eval/runs/{run['id']}")
    assert run["status"] == "completed" and run["completed_cases"] == 1, run
    assert await s.json("GET", f"/api/eval/runs/{run['id']}/results")
    result = await s.json("GET", f"/api/eval/runs/{run['id']}/results/{case_id}")
    assert result["total_tokens"] == 12
    await s.json("GET", f"/api/eval/runs/{run['id']}/results/{case_id}/replay")
    await s.json("GET", "/api/eval/runs")
    await s.json("DELETE", f"/api/eval/runs/{run['id']}")


@pytest.mark.integration
async def test_inspection_report_generation_sharing_export_and_deletion(store, monkeypatch):
    s = store
    ds = await s.datasource()
    from backend.agent import conversation_skills
    from backend.services.inspection_service import InspectionService
    from backend.services.public_share_service import PublicShareService
    monkeypatch.setattr(conversation_skills, "generate_report_with_skills", AsyncMock(return_value={"status": "completed", "content_md": "# 巡检报告\n## 结论\n数据库正常😀。", "skill_executions": [], "error_message": None}))
    async with database.async_session() as db:
        trigger = InspectionTrigger(datasource_id=ds["id"], trigger_type="manual", datasource_metric={"cpu_usage": 32.5})
        db.add(trigger)
        await db.commit()
        trigger_id = trigger.id
        service = InspectionService(database.async_session)
        await service._generate_report(db, trigger_id)
        await db.refresh(trigger)
        assert trigger.is_processed and trigger.report_id
        rid = trigger.report_id
        report = await db.get(Report, rid)
        assert report.status == "completed" and "数据库正常" in report.content_md
    await s.json("GET", "/api/inspections/reports")
    await s.json("GET", f"/api/inspections/reports/{ds['id']}")
    await s.json("GET", f"/api/inspections/reports/detail/{rid}")
    await s.request("GET", f"/api/inspections/reports/export/{rid}/markdown")
    pdf = await s.request("GET", f"/api/inspections/reports/export/{rid}/pdf")
    assert pdf.headers["content-type"] == "application/pdf" and pdf.content.startswith(b"%PDF-")
    token = PublicShareService.create_report_share_token(rid, 60)
    await s.json("GET", f"/api/inspections/reports/public/{rid}", params={"token": token})
    await s.request("GET", f"/api/inspections/reports/public/{rid}/page", params={"token": token})
    await s.json("DELETE", f"/api/inspections/reports/{rid}")
    await s.json("DELETE", f"/api/datasources/{ds['id']}")


@pytest.mark.integration
async def test_builtin_metadata_skills_and_both_collection_paths(store, monkeypatch):
    s = store
    ds = await s.datasource()
    from backend.services import metric_collector, integration_scheduler
    connector = SimpleNamespace(get_status=AsyncMock(return_value={"cpu_usage": 55.5, "connections_active": 3}), close=AsyncMock())
    monkeypatch.setattr(metric_collector, "get_connector", lambda **kwargs: connector)
    await metric_collector.collect_metrics_for_connection(ds["id"])
    assert connector.close.await_count == 1
    async with database.async_session() as db:
        assert await db.scalar(select(func.count()).select_from(DatasourceMetric).where(DatasourceMetric.datasource_id == ds["id"])) >= 1
    integration = await s.json("POST", "/api/integrations", json={
        "integration_id": f"collect_{s.suffix}", "name": "入站采集验收", "integration_type": "inbound_metric",
        "code": "async def fetch_metrics(context, params, datasources):\n    return [{'datasource_id': ds['id'], 'metric_name': 'cpu_usage', 'metric_value': 44.5} for ds in datasources]\n",
    })
    async with database.async_session() as db:
        saved = await db.get(Datasource, ds["id"])
        saved.metric_source = "integration"
        saved.inbound_source = {"integration_id": integration["id"], "enabled": True, "params": {}}
        await db.commit()
    monkeypatch.setattr(integration_scheduler, "_collect_direct_metrics_supplement", AsyncMock(return_value={}))
    start = datetime.now(timezone.utc)
    await integration_scheduler._execute_integration(ds["id"])
    end = datetime.now(timezone.utc)
    async with database.async_session() as db:
        metric = await db.scalar(select(DatasourceMetric).where(DatasourceMetric.datasource_id == ds["id"]).order_by(DatasourceMetric.collected_at.desc()).limit(1))
        assert metric.data["cpu_usage"] == 44.5
        assert start <= metric.collected_at <= end
        log = await db.scalar(select(IntegrationExecutionLog).where(IntegrationExecutionLog.integration_id == integration["id"]).order_by(IntegrationExecutionLog.id.desc()).limit(1))
        assert log.status == "success" and log.execution_time_ms >= 0
    for mode in ("sql", "config", "statistics", "user", "health"):
        parameters = {"query_type": mode}
        if mode == "sql":
            parameters["sql"] = "SELECT id, name FROM datasource ORDER BY id LIMIT 3"
        result = await s.json("POST", "/api/skills/query_system_metadata/test", json={"skill_id": "query_system_metadata", "parameters": parameters})
        assert result["success"] and result["result"]["success"], result
    # The metadata SQL tool must recognize actual ORM names, including skill,
    # app_user and every newer feature table, rather than stale plural aliases.
    for table in database.Base.metadata.sorted_tables:
        result = await s.json("POST", "/api/skills/query_system_metadata/test", json={
            "skill_id": "query_system_metadata", "parameters": {"query_type": "sql", "sql": f"SELECT COUNT(*) AS row_count FROM {table.name}"},
        })
        assert result["success"] and result["result"]["success"], (table.name, result)
    for skill_id, parameters in (
        ("list_datasource", {}), ("list_host", {}), ("get_current_time", {}),
        ("get_metric_history", {"datasource_id": ds["id"], "limit": 5}),
        ("query_monitoring_data", {"datasource_id": ds["id"]}),
        ("query_inspection_report", {}), ("query_alert_statistics", {}),
    ):
        result = await s.json("POST", f"/api/skills/{skill_id}/test", json={"skill_id": skill_id, "parameters": parameters})
        assert result["success"], result
    await s.json("DELETE", f"/api/integrations/{integration['id']}")
    await s.json("DELETE", f"/api/datasources/{ds['id']}")


@pytest.mark.integration
async def test_metric_retention_uses_full_primary_key_and_bounded_batches(store):
    from backend.services.metric_retention_service import purge_metric_history
    s = store
    ds = await s.datasource()
    instant = datetime(2020, 1, 3, tzinfo=timezone.utc)
    cutoff = instant - timedelta(days=1)
    metric_id = 10**12 + int(s.suffix, 16)
    times = [cutoff - timedelta(seconds=i) for i in (3, 2, 1)] + [cutoff, instant]
    async with database.async_session() as db:
        # Core executemany preserves deliberately repeated explicit ids without
        # asking PG insertmanyvalues to correlate RETURNING via its id sentinel.
        await db.execute(DatasourceMetric.__table__.insert(), [
            {"id": metric_id, "datasource_id": ds["id"], "metric_type": "db_status", "collected_at": stamp, "data": {"cpu_usage": 42}} for stamp in times
        ])
        await db.execute(HostMetric.__table__.insert(), [
            {"id": metric_id, "host_id": 0, "collected_at": stamp, "data": {"cpu_usage": 42}} for stamp in times
        ])
        await db.commit()
    assert await purge_metric_history(retention_days=0, current_time=instant) == {"datasource_metric": 0, "host_metric": 0}
    first = await purge_metric_history(retention_days=1, batch_size=2, max_batches=1, current_time=instant)
    assert first == {"datasource_metric": 2, "host_metric": 2}
    second = await purge_metric_history(retention_days=1, batch_size=2, max_batches=1, current_time=instant)
    assert second == {"datasource_metric": 1, "host_metric": 1}
    async with database.async_session() as db:
        for model in (DatasourceMetric, HostMetric):
            assert (await db.scalars(select(model.collected_at).where(model.id == metric_id).order_by(model.collected_at))).all() == [cutoff, instant]
    assert await purge_metric_history(retention_days=1, current_time=instant) == {"datasource_metric": 0, "host_metric": 0}
    await s.json("DELETE", f"/api/datasources/{ds['id']}")


@pytest.mark.integration
async def test_constraints_case_sensitive_identity_and_concurrent_writes(store):
    s = store
    base = f"identity_{s.suffix}"
    async with database.async_session() as db:
        db.add_all([User(username=name, password_hash="local-only") for name in (base, base.upper(), base + " ")])
        await db.commit()
        for name in (base, base.upper(), base + " "):
            assert (await db.scalar(select(User).where(User.username == name))).username == name
        with pytest.raises((IntegrityError, OperationalError)) as failure:
            async with db.begin_nested():
                db.add(SkillRating(skill_id="get_current_time", user_id=s.user_id, rating=6))
                await db.flush()
        if database.get_engine().dialect.name == "mysql":
            assert failure.value.orig.args[0] == 3819  # MySQL CHECK violation
        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                db.add(ScheduledTaskRun(task_id=2147483647, status="pending"))
                await db.flush()
        db.add(User(username=f"after_savepoint_{s.suffix}", password_hash="local-only"))
        await db.commit()
    async def create_same_identity():
        async with database.async_session() as db:
            db.add(User(username=f"concurrent_{s.suffix}", password_hash="local-only"))
            try:
                await db.commit()
                return True
            except IntegrityError:
                await db.rollback()
                return False
    results = await asyncio.gather(*(create_same_identity() for _ in range(8)))
    assert results.count(True) == 1 and results.count(False) == 7


@pytest.mark.integration
async def test_all_metadata_tables_have_real_write_coverage(store):
    missing = set(database.Base.metadata.tables) - WRITTEN_TABLES
    assert not missing, f"Missing real database write coverage: {sorted(missing)}"
    if database.get_engine().dialect.name == "mysql":
        async with database.get_engine().connect() as conn:
            collations = set((await conn.execute(text(
                "SELECT TABLE_COLLATION FROM information_schema.tables "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'"
            ))).scalars())
            assert collations == {"utf8mb4_0900_bin"}
    path = os.environ.get("DBCLAW_METADATA_FEATURE_REPORT")
    if path:
        report = {"database_version": None, "tables_written": sorted(WRITTEN_TABLES), "table_count": len(WRITTEN_TABLES), "http_checks": HTTP_CHECKS,
                  "external_boundaries": ["SSH/OS responses", "AI stream/text responses", "local Python notification integration; no real recipients"], "database_mocked": False}
        async with database.get_engine().connect() as conn:
            report["database_version"] = await conn.scalar(text("SELECT VERSION()"))
        Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
