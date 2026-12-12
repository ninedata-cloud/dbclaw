"""Bounded metric history retention, shared by PostgreSQL and Wodenbase."""
import asyncio
from datetime import datetime, timedelta
import logging

from sqlalchemy import delete, select, tuple_

from backend.config import get_settings
from backend.database import async_session
from backend.models.datasource_metric import DatasourceMetric
from backend.models.host_metric import HostMetric
from backend.utils.datetime_helper import now

logger = logging.getLogger(__name__)


async def purge_metric_history(
    *, retention_days: int, batch_size: int = 1000, max_batches: int = 10,
    current_time: datetime | None = None,
) -> dict[str, int]:
    """Delete expired samples in small transactions; retain the exact cutoff.

    The full composite primary key is used, since id alone is not unique in
    either metric table. Concurrent collectors and retained samples are left
    untouched. Multiple application instances may safely delete the same keys.
    """
    if not 0 <= retention_days <= 36500 or not 1 <= batch_size <= 10000 or not 1 <= max_batches <= 1000:
        raise ValueError("Invalid metric retention limits")
    counts = {"datasource_metric": 0, "host_metric": 0}
    if retention_days == 0:
        return counts
    instant = current_time or now()
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("Metric retention requires an aware current_time")
    cutoff = instant - timedelta(days=retention_days)
    for model in (DatasourceMetric, HostMetric):
        for _ in range(max_batches):
            async with async_session() as db:
                rows = (await db.execute(
                    select(model.id, model.collected_at)
                    .where(model.collected_at < cutoff)
                    .order_by(model.collected_at, model.id)
                    .limit(batch_size)
                )).all()
                if not rows:
                    break
                result = await db.execute(
                    delete(model).where(tuple_(model.id, model.collected_at).in_([tuple(row) for row in rows])),
                    execution_options={"synchronize_session": False},
                )
                await db.commit()
                counts[model.__tablename__] += max(result.rowcount, 0)
            if len(rows) < batch_size:
                break
    return counts


async def run_metric_retention():
    """Run while the app is alive; TaskManager cancels it during shutdown."""
    while True:
        settings = get_settings()
        try:
            counts = await purge_metric_history(
                retention_days=settings.metric_retention_days,
                batch_size=settings.metric_retention_batch_size,
                max_batches=settings.metric_retention_max_batches,
            )
            if any(counts.values()):
                logger.info("Expired metric history removed: %s", counts)
        except Exception:
            logger.exception("Metric history retention failed; retrying on the next interval")
        await asyncio.sleep(settings.metric_retention_interval_seconds)
