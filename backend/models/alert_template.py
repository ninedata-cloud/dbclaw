from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now
from sqlalchemy import Column, Integer, String, Boolean
from sqlalchemy.orm import synonym

from backend.database import Base


class AlertTemplate(Base):
    __tablename__ = "alert_template"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), nullable=False, unique=True, index=True)
    description = Column(LargeText, nullable=True)
    is_enabled = Column("is_enabled", Boolean, nullable=False, default=True)
    is_default = Column(Boolean, nullable=False, default=False)
    template_config = Column(JSONDocument, nullable=False, default=dict)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now(), nullable=False)
    enabled = synonym("is_enabled")
