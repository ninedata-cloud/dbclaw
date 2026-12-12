"""Lossless migration checks; real database test requires two EMPTY PoC databases."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from cryptography.fernet import Fernet
import httpx
import pytest
from sqlalchemy import JSON, func, inspect, null, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from backend.database import Base, metadata_connect_args
from backend.migrations.copy_to_wodenbase import MetadataCopyError, TableDigest, canonical, copy_metadata
from backend.models import (
    ChatMessage, Datasource, DatasourceMetric, DiagnosticSession, DocCategory, DocDocument,
    Host, HostMetric, ScheduledTask, ScheduledTaskRun, User,
)


def test_canonical_preserves_types_but_normalizes_json_numbers():
    assert canonical(Decimal("1.000")) == canonical(1) == canonical(1.0)
    assert canonical(-0.0) == canonical(0)
    assert canonical(Decimal("123456789012345678901234567890.1")) != canonical(Decimal("123456789012345678901234567890.2"))
    assert canonical(True) != canonical(1)
    assert canonical(["number", "1"]) != canonical(1)
    assert canonical({"中": [True, None], "a": 1}) == canonical({"a": 1.0, "中": [True, None]})
    instant = datetime(2026, 12, 11, 8, 1, 2, 123456, tzinfo=timezone.utc)
    assert canonical(instant) == canonical(instant.astimezone(timezone(timedelta(hours=8))))
    with pytest.raises(MetadataCopyError, match="timezone"):
        canonical(instant.replace(tzinfo=None))
    with pytest.raises(MetadataCopyError, match="Non-finite"):
        canonical(float("inf"))


def test_digest_detects_json_precision_and_sql_null_changes():
    table = Host.__table__
    def digest(value, sql_null=False):
        values = [None] * len(table.columns)
        json_columns = [column.name for column in table.columns if isinstance(column.type, JSON)]
        values[list(table.columns.keys()).index("config_data")] = value
        values += [sql_null if name == "config_data" else True for name in json_columns]
        result = TableDigest(table)
        result.add(values)
        return result.result()
    assert digest('{"a":1.0,"b":2}') == digest('{"b":2,"a":1}')
    assert digest('{"n":0.123456789012345678901}') != digest('{"n":0.123456789012345678902}')
    assert digest("null") != digest(None, True)


@pytest.mark.asyncio
async def test_invalid_migration_options_never_open_a_database(mocker):
    engine = mocker.patch("backend.migrations.copy_to_wodenbase.create_async_engine")
    with pytest.raises(MetadataCopyError, match="postgresql\\+asyncpg"):
        await copy_metadata("mysql+aiomysql://source/test", "mysql+aiomysql://target/test")
    with pytest.raises(MetadataCopyError, match="Batch size"):
        await copy_metadata("postgresql+asyncpg://source/test", "mysql+aiomysql://target/test", batch_size=0)
    engine.assert_not_called()


@pytest.mark.asyncio
async def test_preflight_rejects_a_source_filtered_by_row_level_security():
    from backend.migrations.copy_to_wodenbase import _preflight
    source = SimpleNamespace(scalar=AsyncMock(return_value=True))
    target = SimpleNamespace(scalar=AsyncMock())
    with pytest.raises(MetadataCopyError, match="Row-level security"):
        await _preflight(source, target)
    target.scalar.assert_not_awaited()


def test_cli_errors_and_reports_do_not_expose_connection_secrets(tmp_path):
    report = tmp_path / "report.json"
    command = [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/migrate_metadata_to_wodenbase.py"),
               "--check", "--report", str(report)]
    env = {**os.environ,
           "DBCLAW_MIGRATION_SOURCE_URL": "postgresql+asyncpg://private-user:private-password@127.0.0.1:1/private-database",
           "DBCLAW_MIGRATION_TARGET_URL": "mysql+aiomysql://private-user:private-password@127.0.0.1:1/private-database"}
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    content = result.stdout + result.stderr + report.read_text()
    for secret in ("private-user", "private-password", "private-database"):
        assert secret not in content
    assert json.loads(report.read_text())["status"] == "failed"
    assert report.stat().st_mode & 0o777 == 0o600
    original = report.read_bytes()
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1 and report.read_bytes() == original


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_postgres_to_wodenbase_migration(monkeypatch):
    source_url = os.environ.get("DBCLAW_TEST_MIGRATION_SOURCE_URL")
    target_url = os.environ.get("DBCLAW_TEST_MIGRATION_TARGET_URL")
    if not source_url or not target_url:
        pytest.skip("Set DBCLAW_TEST_MIGRATION_SOURCE_URL and DBCLAW_TEST_MIGRATION_TARGET_URL to empty PoC databases")
    for url in (source_url, target_url):
        assert (make_url(url).database or "").startswith("dbclaw_poc_")
    engines = [create_async_engine(url, connect_args=metadata_connect_args(url)) for url in (source_url, target_url)]
    source, target = engines
    try:
        for engine in engines:
            async with engine.connect() as conn:
                assert await conn.run_sync(lambda sync: inspect(sync).get_table_names()) == [], "Use new empty PoC databases"
        await _prepare_source(source)
        from backend.migrations import copy_to_wodenbase as migration
        original_preflight = migration._preflight
        async def check_read_only_snapshot(source_conn, target_conn):
            assert await source_conn.scalar(text("SHOW transaction_read_only")) == "on"
            assert await source_conn.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            return await original_preflight(source_conn, target_conn)
        monkeypatch.setattr(migration, "_preflight", check_read_only_snapshot)
        check = await copy_metadata(source_url, target_url)
        assert check["status"] == "checked" and len(check["tables"]) == len(Base.metadata.tables)
        async with target.connect() as conn:
            assert await conn.run_sync(lambda sync: inspect(sync).get_table_names()) == []

        # Wodenbase currently rounds high precision fractional JSON numbers.
        # Detect this actual incompatibility and roll back instead of approving
        # a copy whose Python JSON decoder has already rounded the source.
        with pytest.raises(MetadataCopyError, match="Verification failed for datasource"):
            await copy_metadata(source_url, target_url, copy=True, batch_size=2)
        await _assert_rollback_and_reset(target)
        async with source.begin() as conn:
            await conn.execute(text("UPDATE datasource SET extra_params = CAST(:payload AS jsonb)"), {
                "payload": '{"decimal":0.125,"big":123456789012345678901234567890,"中文":[true,null]}'})

        # Simulate a later failed verification to exercise cross-table rollback
        # after copying foreign-key children, too.
        original_digest = migration._digest
        async def mismatch(conn, table, batch_size):
            result = await original_digest(conn, table, batch_size)
            if table.name == "scheduled_task_run":
                return {**result, "sha256": "mismatch"}
            return result
        with monkeypatch.context() as patch:
            patch.setattr(migration, "_digest", mismatch)
            with pytest.raises(MetadataCopyError, match="Verification failed"):
                await copy_metadata(source_url, target_url, copy=True, batch_size=2)
        await _assert_rollback_and_reset(target)

        report = await copy_metadata(source_url, target_url, copy=True, batch_size=2)
        assert report["status"] == "copied" and len(report["tables"]) == len(Base.metadata.tables)
        assert report["tables"]["datasource_metric"]["rows"] == 2
        with pytest.raises(MetadataCopyError, match="no tables or views"):
            await copy_metadata(source_url, target_url, copy=True)
        async with target.connect() as conn:
            assert await conn.scalar(select(Datasource.password_encrypted)) == CIPHERTEXT
            assert FERNET.decrypt((await conn.scalar(select(Datasource.password_encrypted))).encode()).decode() == "迁移后的密码"
            assert (await conn.scalar(select(Datasource.deleted_at))).microsecond == 123456
            assert await conn.scalar(select(Datasource.is_deleted)) is True
            assert (await conn.execute(text("SELECT inbound_source IS NULL, extra_params IS NULL FROM datasource"))).one() == (0, 0)
            assert (await conn.execute(text("SELECT data IS NULL FROM host_metric ORDER BY id"))).all() == [(1,), (0,)]
            assert await conn.scalar(select(DocDocument.content)) == LONG_TEXT
            assert await conn.scalar(select(HostMetric.cpu_usage).where(HostMetric.id == 0)) == Decimal("81.5000")
        # Explicit IDs (including zero and a repeated composite-key id) must not
        # break new autoincrement inserts after switching databases.
        async with target.begin() as conn:
            user = await conn.execute(User.__table__.insert().values(username="after-copy", password_hash="unused"))
            assert user.inserted_primary_key[0] > 7000
            metric = await conn.execute(HostMetric.__table__.insert().values(host_id=8000, data={"new": True}))
            assert metric.inserted_primary_key[0] > 9000
            result = await conn.execute(DatasourceMetric.__table__.insert().values(
                datasource_id=8000, metric_type="db_status", data={"qps": 1}, collected_at=INSTANT + timedelta(days=1),
            ))
            assert result.inserted_primary_key[0] > 9000
        await _check_migrated_application(target_url, monkeypatch)
        print(json.dumps(report, ensure_ascii=False))
    finally:
        for engine in engines:
            await engine.dispose()


async def _assert_rollback_and_reset(target):
    async with target.begin() as conn:
        for table in Base.metadata.sorted_tables:
            assert await conn.scalar(select(func.count()).select_from(table)) == 0
        # Test-only reset of the explicitly isolated target after rollback.
        await conn.run_sync(Base.metadata.drop_all)


ENCRYPTION_KEY = Fernet.generate_key()
FERNET = Fernet(ENCRYPTION_KEY)
CIPHERTEXT = FERNET.encrypt("迁移后的密码".encode()).decode()
LONG_TEXT = "# 迁移中文文档\n" + "数据库诊断😀。" * 12000
INSTANT = datetime(2026, 12, 11, 8, 1, 2, 123456, tzinfo=timezone.utc)


async def _prepare_source(engine):
    from backend.utils.security import hash_password
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(User.__table__.insert().values(id=7000, username="admin", password_hash=hash_password("PocLocalOnly#2026"), is_admin=True))
        await conn.execute(Host.__table__.insert().values(id=8000, name="迁移主机", host="127.0.0.1", username="poc", is_deleted=True))
        await conn.execute(Datasource.__table__.insert().values(
            id=8000, name="迁移源", db_type="mysql", host="127.0.0.1", port=1, is_active=False,
            password_encrypted=CIPHERTEXT, is_deleted=True, deleted_at=INSTANT, tags=["生产", "😀"],
            extra_params=JSON.NULL, inbound_source=JSON.NULL,
        ))
        # Bypass Python float conversion when constructing a high precision JSONB number.
        await conn.execute(text("UPDATE datasource SET extra_params = CAST(:payload AS jsonb)"), {
            "payload": '{"decimal":0.123456789012345678901,"big":123456789012345678901234567890,"中文":[true,null]}'})
        for at in (INSTANT, INSTANT + timedelta(seconds=1)):
            await conn.execute(DatasourceMetric.__table__.insert().values(id=9000, datasource_id=8000, metric_type="db_status", data={"qps": 123}, collected_at=at))
        await conn.execute(HostMetric.__table__.insert().values(id=0, host_id=8000, cpu_usage="81.5000", data=null(), collected_at=INSTANT))
        await conn.execute(HostMetric.__table__.insert().values(id=9000, host_id=8000, data=JSON.NULL, collected_at=INSTANT))
        await conn.execute(DocCategory.__table__.insert().values(id=8000, name="迁移分类", db_type="mysql"))
        await conn.execute(DocDocument.__table__.insert().values(id=8000, category_id=8000, title="迁移文档", content=LONG_TEXT))
        await conn.execute(DiagnosticSession.__table__.insert().values(id=8000, user_id=7000, title="迁移会话"))
        await conn.execute(ChatMessage.__table__.insert().values(id=8000, session_id=8000, role="assistant", content="迁移消息"))
        await conn.execute(ScheduledTask.__table__.insert().values(
            id=8000, name="迁移任务", enabled=False, schedule_type="cron", schedule_config={"expression": "0 0 * * *"},
            script_code="async def run(context):\n    return {'ok': True}\n", created_by_id=7000,
        ))
        await conn.execute(ScheduledTaskRun.__table__.insert().values(id=8000, task_id=8000, status="success", result={"中文": True}))


async def _check_migrated_application(url, monkeypatch):
    from backend import database
    from backend.config import get_settings
    from backend.app import create_app
    original_engine, original_factory = database._engine, database._session_factory
    with monkeypatch.context() as env:
        env.setenv("DATABASE_URL", url)
        env.setenv("DEBUG", "false")
        env.setenv("TIMESCALE_ENABLE", "false")
        env.setenv("ENCRYPTION_KEY", ENCRYPTION_KEY.decode())
        env.setenv("PUBLIC_SHARE_SECRET_KEY", uuid4().hex)
        get_settings.cache_clear()
        database._engine = database._session_factory = None
        try:
            app = create_app()
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://migration") as client:
                    assert (await client.get("/health/ready")).status_code == 200
                    response = await client.post("/api/auth/login", json={"username": "admin", "password": "PocLocalOnly#2026"})
                    assert response.status_code == 200, response.text
                    assert (await client.get("/api/auth/me")).json()["id"] == 7000
                    response = await client.get("/api/docs/8000")
                    assert response.status_code == 200 and response.json()["content"] == LONG_TEXT
                    from backend.utils.encryption import decrypt_value
                    assert decrypt_value(CIPHERTEXT) == "迁移后的密码"
        finally:
            from backend.services import scheduled_task_scheduler
            if scheduled_task_scheduler.scheduler is not None:
                scheduled_task_scheduler.scheduler.shutdown(wait=False)
                scheduled_task_scheduler.scheduler = None
            if database._engine is not None:
                await database._engine.dispose()
            database._engine, database._session_factory = original_engine, original_factory
            get_settings.cache_clear()
