from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now
from sqlalchemy import BigInteger, Column, Integer, String, Boolean
from sqlalchemy.orm import synonym
from backend.database import Base


class InspectionTrigger(Base):
    """Audit trail of inspection events (scheduled/manual/anomaly)"""
    __tablename__ = "inspection_trigger"

    id = Column(Integer, primary_key=True, index=True)
    datasource_id = Column(Integer, nullable=False, index=True)
    trigger_type = Column(String(20), nullable=False)  # 'scheduled', 'manual', 'anomaly', 'connection_failure'
    trigger_reason = Column(String(500), nullable=True)  # e.g., "CPU 95% > 80% for 60s"
    requested_locale = Column(String(35), nullable=False, default="zh-CN", server_default="zh-CN")
    requested_timezone = Column(String(64), nullable=False, default="Asia/Shanghai", server_default="Asia/Shanghai")
    datasource_metric = Column(JSONDocument, nullable=True)  # metrics at trigger time
    triggered_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False, index=True)
    is_processed = Column("is_processed", Boolean, default=False, nullable=False)
    report_id = Column(Integer, nullable=True)
    alert_id = Column(BigInteger, nullable=True, index=True)
    error_message = Column(LargeText, nullable=True)  # 报告生成失败时的错误信息
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now(), nullable=False)
    processed = synonym("is_processed")
