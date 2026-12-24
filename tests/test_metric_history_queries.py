"""History filters and projections must survive compilation for both stores."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import mysql, postgresql

from backend.routers import host_detail, hosts, metrics


def session(*results):
    return AsyncMock(execute=AsyncMock(side_effect=results))


def sql(stmt, dialect):
    return " ".join(str(stmt.compile(
        dialect=dialect, compile_kwargs={"literal_binds": True}
    )).split())


@pytest.mark.parametrize("dialect", [postgresql.dialect(), mysql.dialect()])
@pytest.mark.parametrize("kind", ["db_status", "os_metrics", None])
async def test_history_filters_before_limit_in_one_projected_query(dialect, kind):
    result = MagicMock()
    db = session(result)
    start = datetime(2026, 12, 9, 16, tzinfo=timezone(timedelta(hours=8)))
    await metrics.get_metrics(7, kind, start, start + timedelta(hours=1), limit=10, db=db)
    db.execute.assert_awaited_once()
    stmt = db.execute.await_args.args[0]
    assert list(stmt.selected_columns.keys()) == ["id", "datasource_id", "metric_type", "data", "collected_at"]
    query = sql(stmt, dialect)
    assert "datasource_metric.datasource_id = 7" in query
    if kind:
        assert f"datasource_metric.metric_type = '{kind}'" in query
    else:
        assert "datasource_metric.metric_type =" not in query
    assert "collected_at >= '2026-12-09 08:00:00" in query
    assert "collected_at <= '2026-12-09 09:00:00" in query
    assert "ORDER BY datasource_metric.collected_at DESC, datasource_metric.id DESC LIMIT 10" in query


async def test_relative_window_takes_precedence_and_uses_a_single_clock_read(monkeypatch):
    clock = MagicMock(return_value=datetime(2026, 12, 9, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(metrics, "now", clock)
    db = session(MagicMock())
    await metrics.get_metrics(1, "db_status", datetime(2025, 1, 1), datetime(2025, 1, 2),
                              minutes=15, limit=100, db=db)
    clock.assert_called_once()
    query = sql(db.execute.await_args.args[0], postgresql.dialect())
    assert "collected_at >= '2026-12-09 00:45:00" in query
    assert "2025-" not in query


async def test_dashboard_uses_one_latest_lookup_for_all_sources():
    db = session(MagicMock(), MagicMock(), MagicMock())
    payload = await metrics.get_batch_dashboard([1, 2, 3], db=db)
    assert list(payload) == ["1", "2", "3"]
    assert all(item["metric"] is None for item in payload.values())
    queries = [sql(call.args[0], postgresql.dialect()) for call in db.execute.await_args_list]
    lookups = [q for q in queries if "FROM datasource_metric" in q]
    assert len(lookups) == 1
    assert "JOIN LATERAL" in lookups[0]
    assert "ORDER BY datasource_metric.collected_at DESC, datasource_metric.id DESC LIMIT 1" in lookups[0]


@pytest.mark.parametrize("detail", [True, False])
async def test_host_history_only_reads_response_columns(detail):
    db = session(MagicMock(), MagicMock())
    if detail:
        await host_detail.get_host_metric(5, db=db)
    else:
        await hosts.get_host_metric(5, db=db)
    stmt = db.execute.await_args.args[0]
    expected = {"cpu_usage", "memory_usage", "disk_usage", "collected_at"}
    if detail:
        expected.add("data")
    assert set(stmt.selected_columns.keys()) == expected


async def test_host_list_keeps_hosts_without_samples_and_does_not_fetch_json():
    db = session(MagicMock())
    assert await hosts.list_host(db) == []
    db.execute.assert_awaited_once()
    stmt = db.execute.await_args.args[0]
    for dialect in (postgresql.dialect(), mysql.dialect()):
        query = sql(stmt, dialect)
        assert "LEFT OUTER JOIN LATERAL" in query
        assert "host_metric.host_id = host.id" in query
        assert "host_metric.data" not in query
        assert "config_data" not in query
        assert "password_encrypted" not in query
