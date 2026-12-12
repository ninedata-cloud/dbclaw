from backend.storage_types import UTCDateTime, JSONDocument, storage_now
from sqlalchemy import Column, Integer, String, Boolean
from sqlalchemy.orm import synonym
from backend.database import Base


class IntegrationBotBinding(Base):
    __tablename__ = "integration_bot_binding"

    id = Column(Integer, primary_key=True, index=True)
    integration_id = Column(Integer, nullable=False, index=True)
    code = Column(String(100), nullable=False, unique=True, index=True)
    name = Column(String(200), nullable=False)
    is_enabled = Column("is_enabled", Boolean, nullable=False, default=True, index=True)
    params = Column(JSONDocument, nullable=False, default=dict)
    created_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), onupdate=storage_now())
    enabled = synonym("is_enabled")
