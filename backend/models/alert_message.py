from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now, json_object_default
from sqlalchemy import BigInteger, Column, Integer, String, Numeric, Index
from backend.database import Base


class AlertMessage(Base):
    __tablename__ = "alert_message"
    __table_args__ = (
        Index('idx_alert_message_event_created_at', 'event_id', 'created_at'),
        Index('idx_alert_message_status_created_at_id', 'status', 'created_at', 'id'),
        # 新增：支持按数据源和状态查询（优化告警列表查询）
        Index('idx_alert_message_datasource_status', 'datasource_id', 'status', 'created_at'),
        # 新增：支持按类型和状态查询（优化告警统计查询）
        Index('idx_alert_message_type_status', 'alert_type', 'status', 'created_at'),
    )

    id = Column(BigInteger, primary_key=True, index=True)
    datasource_id = Column(Integer, nullable=False, index=True)
    alert_type = Column(String(50), nullable=False, index=True)  # threshold_violation, custom_expression, system_error, ai_policy_violation
    severity = Column(String(20), nullable=False, index=True)  # critical, high, medium, low
    title = Column(String(255), nullable=False)
    content = Column(LargeText, nullable=False)
    message_code = Column(String(120), nullable=True, index=True)
    message_params = Column(JSONDocument, nullable=False, default=dict, server_default=json_object_default)
    content_locale = Column(String(35), nullable=False, default="zh-CN", server_default="zh-CN")
    metric_name = Column(String(100), nullable=True)
    metric_value = Column(Numeric(22, 4), nullable=True)
    threshold_value = Column(Numeric(22, 4), nullable=True)
    trigger_reason = Column(LargeText, nullable=True)
    status = Column(String(20), nullable=False, default="active", index=True)  # active, acknowledged, resolved
    acknowledged_by = Column(Integer, nullable=True)
    acknowledged_at = Column(UTCDateTime(timezone=True), nullable=True)
    resolved_at = Column(UTCDateTime(timezone=True), nullable=True)
    resolved_value = Column(Numeric(22, 4), nullable=True)  # metric value at time of recovery
    event_id = Column(Integer, nullable=True, index=True)
    notified_at = Column(UTCDateTime(timezone=True), nullable=True, index=True)  # 首次通知完成时间，非空表示已通知
    created_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), index=True)
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), onupdate=storage_now())
