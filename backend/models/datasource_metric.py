from backend.storage_types import UTCDateTime, JSONDocument, storage_now
from sqlalchemy import BigInteger, Column, Integer, String, Index, PrimaryKeyConstraint
from backend.database import Base


class DatasourceMetric(Base):
    __tablename__ = "datasource_metric"

    id = Column(BigInteger, autoincrement=True, nullable=False)
    datasource_id = Column(Integer, nullable=False, index=True)
    metric_type = Column(String(50), nullable=False)  # db_status, os_metrics, slow_queries, etc.
    data = Column(JSONDocument, nullable=False)
    collected_at = Column(UTCDateTime(timezone=True), nullable=False, index=True)  # 移除 server_default，由代码显式设置本地时间
    created_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), onupdate=storage_now())

    __table_args__ = (
        PrimaryKeyConstraint("id", "collected_at", name="datasource_metric_pkey"),
        Index('idx_datasource_metric_composite', 'datasource_id', 'metric_type', 'collected_at'),
        Index('idx_datasource_metric_latest_lookup', datasource_id, metric_type, collected_at.desc(), id.desc()),
    )
