from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now
from sqlalchemy import Boolean, Column, Integer, String
from sqlalchemy.orm import synonym

from backend.database import Base


class AlertAIPolicy(Base):
    __tablename__ = "alert_ai_policy"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(120), nullable=False, unique=True, index=True)
    description = Column(LargeText, nullable=True)
    rule_text = Column(LargeText, nullable=False)
    is_enabled = Column("is_enabled", Boolean, default=True, nullable=False, index=True)
    model_id = Column(Integer, nullable=True)
    analysis_strategy = Column(String(32), nullable=False, default="candidate_only")
    analysis_config = Column(JSONDocument, nullable=False, default=dict)
    compiled_trigger_profile = Column(JSONDocument, nullable=True)
    compile_status = Column(String(20), nullable=False, default="pending", index=True)
    compile_error = Column(LargeText, nullable=True)
    compiled_at = Column(UTCDateTime(timezone=True), nullable=True)
    created_by = Column(Integer, nullable=True)
    updated_by = Column(Integer, nullable=True)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now(), nullable=False)
    enabled = synonym("is_enabled")
