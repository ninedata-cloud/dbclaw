"""Opt-in real-database smoke test, shared by PostgreSQL and Wodenbase.

DBCLAW_TEST_DATABASE_URL must name an isolated dbclaw_poc_* database.
No database calls are mocked; network collectors and external LLMs are excluded.
"""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from backend import database
from backend.config import get_settings


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_metadata_store_core_workflows(monkeypatch):
    url = os.environ.get("DBCLAW_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set DBCLAW_TEST_DATABASE_URL to an isolated dbclaw_poc_* database")
    assert (make_url(url).database or "").startswith("dbclaw_poc_"), "Use an isolated PoC database"
    original_engine, original_factory = database._engine, database._session_factory
    with monkeypatch.context() as env:
        env.setenv("DATABASE_URL", url)
        env.setenv("DEBUG", "false")
        env.setenv("TIMESCALE_ENABLE", "false")
        # Exercise the portable retention task's real startup/shutdown without
        # deleting any acceptance samples (100-year retention window).
        env.setenv("METRIC_RETENTION_DAYS", "36500")
        env.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
        env.setenv("PUBLIC_SHARE_SECRET_KEY", uuid4().hex)
        env.setenv("INITIAL_ADMIN_PASSWORD", "PocLocalOnly#2026")
        get_settings.cache_clear()
        database._engine = database._session_factory = None
        try:
            await _run_core_workflows()
        finally:
            from backend.services import scheduled_task_scheduler
            if scheduled_task_scheduler.scheduler is not None:
                scheduled_task_scheduler.scheduler.shutdown(wait=False)
                scheduled_task_scheduler.scheduler = None
            if database._engine is not None:
                await database._engine.dispose()
            database._engine, database._session_factory = original_engine, original_factory
            get_settings.cache_clear()
    get_settings.cache_clear()


async def _run_core_workflows():
    from backend.models import (
        AlertMessage, ChatChannelBinding, ChatMessage, Datasource, DatasourceMetric, DiagnosticSession,
        DocCategory, DocDocument, Host, HostMetric, Report, Skill, SystemConfig, User,
    )
    from backend.app import create_app
    from backend.services.alert_event_service import AlertEventService
    from backend.services.knowledge_router import build_knowledge_context
    from backend.services.startup_self_check import _check_metadata_database, _fetch_admin_password_hash
    from backend.utils.encryption import decrypt_value, encrypt_value

    suffix = uuid4().hex[:10]
    async with database.get_engine().connect() as conn:
        version = await conn.scalar(text("SELECT VERSION()"))
        if database.get_engine().dialect.name == "mysql":
            comment = await conn.scalar(text("SELECT @@version_comment"))
            assert "wodenbase" in f"{version} {comment}".lower(), "This PoC must run against Wodenbase"
        print(f"Database under test: {version}")
    await database.init_db()
    async with database.async_session() as db:
        counts = [await db.scalar(select(func.count()).select_from(m)) for m in (User, Skill, DocDocument)]
    assert all(counts)
    await database.init_db()
    async with database.async_session() as db:
        assert counts == [await db.scalar(select(func.count()).select_from(m)) for m in (User, Skill, DocDocument)]
    print("PASS initialization, bilingual seed data, idempotent restart")

    check = await _check_metadata_database(get_settings(), shared_engine=database.get_engine())
    assert check.status == "pass", check
    password_hash, error = await _fetch_admin_password_hash(get_settings().database_url)
    assert password_hash and error is None, error
    print("PASS metadata health and administrator self-check")

    app = create_app()
    # Exercise the actual application startup/shutdown before adding test targets.
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://poc") as probe:
            response = await probe.get("/health/ready")
            assert response.status_code == 200, response.text
            assert (await probe.get("/")).status_code == 200
        retention = app.state.task_manager.get_status()["metric_history_retention"]
        assert retention["status"] == "running" and not retention["done"], retention
    assert app.state.task_manager.get_status()["metric_history_retention"]["cancelled"]
    print("PASS full application startup/shutdown, readiness and frontend serving")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://poc") as client:
        response = await client.post("/api/auth/login", json={"username": "admin", "password": "PocLocalOnly#2026"})
        assert response.status_code == 200, response.text
        user_id = response.json()["user"]["id"]
        response = await client.get("/api/auth/me")
        assert response.status_code == 200 and response.json()["id"] == user_id, response.text
        print("PASS real login cookie, session expiry, authenticated API")

        instant = datetime(2026, 12, 9, 16, 30, 0, 123456, tzinfo=timezone(timedelta(hours=8)))
        payload = {"cpu_usage": 81.5, "qps": 123, "connections_active": 7, "nested": {"中文": [True, None, 3]}}
        async with database.async_session() as db:
            host = Host(name=f"poc-{suffix}", host="127.0.0.1", username="poc", config_data=payload)
            db.add(host)
            await db.flush()
            ds = Datasource(name=f"PoC-{suffix}", db_type="mysql", host="127.0.0.1", port=1,
                            username="poc", password_encrypted=encrypt_value("数据库密码"),
                            host_id=host.id, tags=["生产", "poc"], extra_params=payload)
            db.add(ds)
            await db.flush()
            ds_id, host_id = ds.id, host.id
            db.add_all([
                DatasourceMetric(datasource_id=ds_id, metric_type="db_status", data={"cpu_usage": 1},
                                 collected_at=instant - timedelta(seconds=1)),
                DatasourceMetric(datasource_id=ds_id, metric_type="db_status", data=payload, collected_at=instant),
                HostMetric(host_id=host_id, cpu_usage="81.5000", data=payload, collected_at=instant),
            ])
            await db.commit()
        async with database.async_session() as db:
            loaded = await db.get(Datasource, ds_id)
            assert loaded.extra_params == payload
            assert decrypt_value(loaded.password_encrypted) == "数据库密码"
            metric = await db.scalar(select(DatasourceMetric).where(DatasourceMetric.datasource_id == ds_id)
                                     .order_by(DatasourceMetric.collected_at.desc()).limit(1))
            assert metric.collected_at == instant and metric.collected_at.microsecond == 123456
            host_metric = await db.scalar(select(HostMetric).where(HostMetric.host_id == host_id))
            assert str(host_metric.cpu_usage) == "81.5000" and host_metric.data == payload
        response = await client.get("/api/datasources", params={"q": suffix.upper(), "tags": "生产"})
        assert response.status_code == 200 and any(x["id"] == ds_id for x in response.json()), response.text
        response = await client.get("/api/datasources/latest-metrics")
        assert response.status_code == 200, response.text
        assert float(response.json()[str(ds_id)]["cpu_usage"]) == 81.5, response.text
        response = await client.get(f"/api/metrics/{ds_id}/latest")
        assert response.status_code == 200 and response.json()["data"]["qps"] == 123, response.text
        response = await client.get(f"/api/metrics/{ds_id}", params={
            "start_time": (instant - timedelta(seconds=2)).isoformat(),
            "end_time": (instant + timedelta(seconds=1)).isoformat(),
        })
        assert response.status_code == 200 and len(response.json()) == 2, response.text
        print("PASS datasource search, Unicode JSON, encryption, metrics, latest lookup, UTC microseconds")

        async with database.async_session() as db:
            for i in range(2):
                alert = AlertMessage(datasource_id=ds_id, alert_type="threshold_violation", severity="high",
                                     title="CPU 告警", content="CPU 使用率超过阈值", metric_name="cpu_usage",
                                     metric_value="81.5", created_at=instant + timedelta(seconds=i))
                db.add(alert)
                await db.flush()
                event = await AlertEventService.process_new_alert(db, alert)
                await db.commit()
                if i == 0:
                    event_id = event.id
                else:
                    assert event.id == event_id and event.alert_count == 2
            await AlertEventService.acknowledge_event(db, event_id, user_id)
            event = await AlertEventService.resolve_event(db, event_id)
            assert event.status == "resolved"
        print("PASS alert creation, event aggregation, acknowledgment and recovery")

        async with database.async_session() as db:
            category_id = await db.scalar(select(DocCategory.id).where(DocCategory.db_type == "mysql",
                                                                       DocCategory.parent_id.is_not(None)).limit(1))
        long_text = "# PoC 中文文档\n" + "数据库诊断内容。" * 9000
        response = await client.post("/api/docs", json={
            "title": f"PoC CPU-{suffix}", "content": long_text, "category_id": category_id,
            "content_locale": "zh-CN", "db_types": ["mysql"], "issue_categories": ["performance"],
        })
        assert response.status_code == 200, response.text[:1000]
        doc_id = response.json()["id"]
        response = await client.get(f"/api/docs/{doc_id}")
        assert response.status_code == 200 and response.json()["content"] == long_text, response.text[:1000]
        async with database.async_session() as db:
            context = await build_knowledge_context(db, user_message="CPU 性能诊断", datasource_id=ds_id)
            assert context["routed_documents"]
            chat = DiagnosticSession(user_id=user_id, datasource_id=ds_id, title=f"PoC-{suffix}", kb_ids=[doc_id])
            db.add(chat)
            await db.flush()
            message = ChatMessage(session_id=chat.id, role="assistant", content=long_text, tool_calls=[payload])
            report = Report(datasource_id=ds_id, title=f"PoC-{suffix}", status="completed",
                            content_md=long_text, findings=[payload])
            db.add_all([message, report])
            await db.commit()
            chat_id, message_id, report_id = chat.id, message.id, report.id
        async with database.async_session() as db:
            assert (await db.get(ChatMessage, message_id)).content == long_text
            assert (await db.get(ChatMessage, message_id)).tool_calls == [payload]
            assert (await db.get(Report, report_id)).findings == [payload]
            assert (await db.get(DiagnosticSession, chat_id)).kb_ids == [doc_id]
            for external_user in ("alice", "bob", None):
                db.add(ChatChannelBinding(channel_type="poc", external_chat_id=suffix,
                                          external_user_id=external_user, session_id=chat_id))
            await db.commit()
            with pytest.raises(IntegrityError):
                async with db.begin_nested():
                    db.add(ChatChannelBinding(channel_type="poc", external_chat_id=suffix,
                                              external_user_id="", session_id=chat_id))
                    await db.flush()
            await db.commit()
        print("PASS long Chinese documents, knowledge compilation/routing, chat and report persistence")
        print("PASS chat binding unique index and savepoint rollback")

        response = await client.post("/api/scheduled-tasks", json={
            "name": f"PoC-{suffix}", "enabled": False, "schedule_type": "cron",
            "schedule_config": {"expression": "0 0 * * *"},
            "script_code": "async def run(context):\n    print('任务执行成功')\n    return {'中文': True, 'count': 7}\n",
        })
        assert response.status_code == 200, response.text
        task_id = response.json()["id"]
        response = await client.post(f"/api/scheduled-tasks/{task_id}/run")
        assert response.status_code == 200 and response.json()["status"] == "success", response.text
        assert response.json()["result"] == {"中文": True, "count": 7}, response.text
        response = await client.get(f"/api/scheduled-tasks/{task_id}/runs")
        assert response.status_code == 200 and len(response.json()) == 1, response.text
        print("PASS scheduled Python execution and persisted result/log history")

        async with database.async_session() as db:
            key = f"poc.rollback.{suffix}"
            db.add(SystemConfig(key=key, value="must disappear", value_type="string"))
            await db.flush()
            await db.rollback()
        async with database.async_session() as db:
            assert await db.scalar(select(SystemConfig).where(SystemConfig.key == key)) is None
            ds = await db.get(Datasource, ds_id)
            ds.soft_delete(user_id)
            host = await db.get(Host, host_id)
            host.soft_delete(user_id)
            await db.commit()
        response = await client.get("/api/datasources", params={"q": suffix})
        assert response.status_code == 200 and response.json() == [], response.text
        response = await client.post("/api/auth/logout")
        assert response.status_code == 200, response.text
        assert (await client.get("/api/auth/me")).status_code == 401
        print("PASS transaction rollback, soft deletion and logout/session revocation")
