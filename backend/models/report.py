from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now
from sqlalchemy import BigInteger, Column, Integer, String, Index
from backend.database import Base
from backend.models.soft_delete import SoftDeleteMixin


class Report(SoftDeleteMixin, Base):
    __tablename__ = "report"
    __table_args__ = (
        Index('idx_report_datasource_id', 'datasource_id'),
        Index('idx_report_datasource_created_at', 'datasource_id', 'created_at'),
        Index('idx_report_status', 'status'),
        Index('idx_report_trigger_type', 'trigger_type'),
        Index('idx_report_created_at', 'created_at'),
        Index('idx_report_composite', 'datasource_id', 'status', 'trigger_type', 'created_at'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    datasource_id = Column(Integer, nullable=False)
    title = Column(String(200), nullable=False)
    report_type = Column(String(50), default="comprehensive")  # comprehensive, performance, security
    status = Column(String(20), default="generating")  # generating, completed, partial, timed_out, awaiting_confirm, failed
    summary = Column(LargeText, nullable=True)
    content_md = Column(LargeText, nullable=True)
    content_html = Column(LargeText, nullable=True)
    findings = Column(JSONDocument, nullable=True)
    created_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), onupdate=storage_now())
    completed_at = Column(UTCDateTime(timezone=True), nullable=True)  # Terminal timestamp once report leaves generating state

    # AI-related columns
    ai_model_id = Column(Integer, nullable=True)  # Which AI model was used
    kb_ids = Column(JSONDocument, nullable=True)  # Knowledge bases used during analysis
    generation_method = Column(String(20), default="rule-based")  # "ai" or "rule-based"
    generation_locale = Column(String(35), nullable=False, default="zh-CN", server_default="zh-CN")
    generation_timezone = Column(String(64), nullable=False, default="Asia/Shanghai", server_default="Asia/Shanghai")
    error_message = Column(LargeText, nullable=True)  # Error details if generation failed

    # Inspection trigger columns
    trigger_type = Column(String(20), nullable=True)  # 'scheduled', 'manual', 'anomaly'
    trigger_id = Column(Integer, nullable=True)
    alert_id = Column(BigInteger, nullable=True, index=True)
    trigger_reason = Column(String(500), nullable=True)  # e.g., "CPU 95% > 80% for 60s"

    # AI inspection columns
    skill_executions = Column(JSONDocument, nullable=True)  # Audit trail of skills called
    ai_conversation_id = Column(Integer, nullable=True)  # Link to diagnostic_session
