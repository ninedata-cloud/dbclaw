"""Shared read paths for the monitor, dashboard and WebSocket snapshots."""
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.datasource_metric import DatasourceMetric
from backend.models.host_metric import HostMetric


HOST_CHART_COLUMNS = (
    HostMetric.collected_at, HostMetric.cpu_usage, HostMetric.memory_usage, HostMetric.disk_usage,
)


def datasource_snapshots(
    datasource_id,
    metric_type: str | None,
    *,
    limit: int,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
):
    """Use collection time, including for backfilled metrics. ID breaks ties."""
    m = DatasourceMetric
    query = select(m.id, m.datasource_id, m.metric_type, m.data, m.collected_at).where(
        m.datasource_id == datasource_id
    )
    if metric_type is not None:
        query = query.where(m.metric_type == metric_type)
    if start_time is not None:
        query = query.where(m.collected_at >= start_time)
    if end_time is not None:
        query = query.where(m.collected_at <= end_time)
    return query.order_by(m.collected_at.desc(), m.id.desc()).limit(limit)


async def latest_snapshot(db: AsyncSession, datasource_id: int, metric_type: str = "db_status"):
    result = await db.execute(datasource_snapshots(datasource_id, metric_type, limit=1))
    return result.one_or_none()
