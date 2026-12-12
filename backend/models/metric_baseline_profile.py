from backend.storage_types import UTCDateTime, storage_now
from sqlalchemy import Column, Integer, String, Numeric, UniqueConstraint

from backend.database import Base


class MetricBaselineProfile(Base):
    __tablename__ = "metric_baseline_profile"
    __table_args__ = (
        UniqueConstraint(
            "datasource_id",
            "metric_name",
            "weekday",
            "hour",
            name="uq_metric_baseline_profile_slot",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    datasource_id = Column(Integer, nullable=False, index=True)
    metric_name = Column(String(100), nullable=False, index=True)
    weekday = Column(Integer, nullable=False, index=True)
    hour = Column(Integer, nullable=False, index=True)
    sample_count = Column(Integer, nullable=False, default=0)
    avg_value = Column(Numeric(22, 4), nullable=True)
    min_value = Column(Numeric(22, 4), nullable=True)
    max_value = Column(Numeric(22, 4), nullable=True)
    p50_value = Column(Numeric(22, 4), nullable=True)
    p95_value = Column(Numeric(22, 4), nullable=True)
    stddev_value = Column(Numeric(22, 4), nullable=True)
    last_snapshot_at = Column(UTCDateTime(timezone=True), nullable=True, index=True)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now(), nullable=False)
