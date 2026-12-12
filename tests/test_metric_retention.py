import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from backend.config import Settings
from backend.services import metric_retention_service as retention


@pytest.mark.asyncio
async def test_retention_is_disabled_without_opening_database(mocker):
    session = mocker.patch.object(retention, "async_session")
    assert await retention.purge_metric_history(retention_days=0) == {"datasource_metric": 0, "host_metric": 0}
    session.assert_not_called()


@pytest.mark.parametrize("options", [
    {"metric_retention_days": -1}, {"metric_retention_batch_size": 0},
    {"metric_retention_batch_size": 10001}, {"metric_retention_max_batches": 0},
    {"metric_retention_interval_seconds": 0},
])
def test_retention_settings_reject_unbounded_or_invalid_work(options):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **options)


@pytest.mark.asyncio
async def test_retention_rejects_naive_clock_before_opening_database(mocker):
    session = mocker.patch.object(retention, "async_session")
    with pytest.raises(ValueError, match="aware"):
        await retention.purge_metric_history(retention_days=1, current_time=datetime(2020, 1, 3))
    session.assert_not_called()


@pytest.mark.asyncio
async def test_retention_worker_retries_failures_and_can_be_cancelled(mocker):
    settings = SimpleNamespace(metric_retention_days=30, metric_retention_batch_size=100,
                               metric_retention_max_batches=2, metric_retention_interval_seconds=60)
    mocker.patch.object(retention, "get_settings", return_value=settings)
    purge = mocker.patch.object(retention, "purge_metric_history", new=AsyncMock(side_effect=[OSError("temporary"), {"datasource_metric": 2, "host_metric": 1}]))
    sleep = mocker.patch.object(retention.asyncio, "sleep", new=AsyncMock(side_effect=[None, asyncio.CancelledError()]))
    with pytest.raises(asyncio.CancelledError):
        await retention.run_metric_retention()
    assert purge.await_count == 2 and sleep.await_count == 2
