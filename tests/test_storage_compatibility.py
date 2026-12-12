from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from backend.database import Base, metadata_connect_args
from backend.storage_types import UTCDateTime
import backend.models  # noqa: F401


@pytest.mark.parametrize("dialect", [postgresql.dialect(), mysql.dialect()])
def test_metadata_compiles_for_both_stores(dialect):
    for table in Base.metadata.sorted_tables:
        str(CreateTable(table).compile(dialect=dialect))
        for index in table.indexes:
            str(CreateIndex(index).compile(dialect=dialect))
    ddl = str(CreateTable(Base.metadata.tables["doc_document"]).compile(dialect=dialect))
    if dialect.name == "postgresql":
        assert "JSONB" in ddl
        assert "TIMESTAMP WITH TIME ZONE" in ddl
        assert "content TEXT" in ddl
    else:
        assert "JSONB" not in ddl
        assert "content LONGTEXT" in ddl
        assert "DATETIME(6)" in ddl
        assert "CURRENT_TIMESTAMP(6)" in ddl
        for table in Base.metadata.sorted_tables:
            table_ddl = str(CreateTable(table).compile(dialect=dialect))
            assert "utf8mb4_0900_bin" in table_ddl
            assert "utf8mb4" in table_ddl
    index = next(i for i in Base.metadata.tables["chat_channel_binding"].indexes
                 if i.name == "uq_chat_channel_binding_channel_chat_user")
    index_ddl = str(CreateIndex(index).compile(dialect=dialect))
    assert "coalesce(external_user_id," in index_ddl


def test_mysql_datetime_preserves_instant_and_microseconds():
    value = datetime(2026, 12, 9, 16, 30, 0, 123456, tzinfo=timezone(timedelta(hours=8)))
    kind = UTCDateTime(timezone=True)
    bound = kind.process_bind_param(value, mysql.dialect())
    assert bound == datetime(2026, 12, 9, 8, 30, 0, 123456)
    assert bound.tzinfo is None
    assert kind.process_result_value(bound, mysql.dialect()) == value
    assert kind.process_bind_param(value, postgresql.dialect()) is value


def test_metadata_connect_args_are_driver_specific():
    assert metadata_connect_args("postgresql+asyncpg://localhost/test") == {"ssl": False}
    args = metadata_connect_args("mysql+aiomysql://localhost/test")
    assert "ssl" not in args
    assert args["init_command"] == "SET time_zone = '+00:00'"
    with pytest.raises(RuntimeError):
        metadata_connect_args("sqlite:///test.db")


@pytest.mark.asyncio
async def test_wodenbase_migrations_do_not_execute_postgres_upgrade_sql(mocker):
    from backend.migrations import runner, wodenbase
    mocker.patch("backend.database.get_engine", return_value=SimpleNamespace(dialect=SimpleNamespace(name="mysql")))
    validate = mocker.patch.object(wodenbase, "validate_existing_schema", new_callable=AsyncMock)
    seed = mocker.patch.object(wodenbase, "seed_defaults", new_callable=AsyncMock)
    pg_upgrade = AsyncMock(side_effect=AssertionError("PostgreSQL SQL must not run"))
    mocker.patch.object(runner, "POST_CREATE_MIGRATIONS", [pg_upgrade])
    await runner.run_pre_create_migrations()
    await runner.run_post_create_migrations()
    validate.assert_awaited_once()
    seed.assert_awaited_once()
    pg_upgrade.assert_not_awaited()


@pytest.mark.asyncio
async def test_wodenbase_health_reuses_shared_engine(mocker):
    from backend.config import Settings
    from backend.services.startup_self_check import _check_metadata_database
    conn = SimpleNamespace(execute=AsyncMock())
    context = AsyncMock()
    context.__aenter__.return_value = conn
    engine = SimpleNamespace(connect=MagicMock(return_value=context), dispose=AsyncMock())
    settings = Settings(database_url="mysql+aiomysql://localhost/dbclaw_poc_test")
    check = await _check_metadata_database(settings, shared_engine=engine)
    assert check.status == "pass"
    conn.execute.assert_awaited_once()
    engine.dispose.assert_not_awaited()
    conn.execute.side_effect = OSError("unreachable")
    check = await _check_metadata_database(settings, shared_engine=engine)
    assert check.status == "fail" and check.severity == "blocker"


@pytest.mark.asyncio
async def test_wodenbase_rejects_legacy_tables_missing_fields(mocker):
    from backend.migrations import wodenbase
    inspector = SimpleNamespace(
        get_table_names=lambda: ["app_user"],
        get_columns=lambda name: [{"name": "id"}],
    )
    mocker.patch.object(wodenbase, "inspect", return_value=inspector)
    conn = SimpleNamespace(run_sync=AsyncMock(side_effect=lambda validate: validate(object())))
    context = AsyncMock()
    context.__aenter__.return_value = conn
    mocker.patch.object(wodenbase, "get_engine", return_value=SimpleNamespace(connect=lambda: context))
    with pytest.raises(RuntimeError, match="app_user is missing columns"):
        await wodenbase.validate_existing_schema()
