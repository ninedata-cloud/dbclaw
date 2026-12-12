from backend.storage_types import UTCDateTime, storage_now
from sqlalchemy import Column, Integer, String, Boolean
from backend.database import Base
from sqlalchemy.dialects.mysql import LONGTEXT


def _string(length):
    # Leave the existing unbounded PostgreSQL columns unchanged.
    return String().with_variant(String(length), "mysql")


class AIModel(Base):
    __tablename__ = "ai_model"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(_string(255), unique=True, nullable=False)
    provider = Column(_string(100), nullable=False)
    protocol = Column(_string(100), nullable=False, default="openai")
    api_key_encrypted = Column(String().with_variant(LONGTEXT(), "mysql"), nullable=False)
    base_url = Column(_string(2048), nullable=False)
    model_name = Column(_string(255), nullable=False)
    context_window = Column(Integer, nullable=True)
    reasoning_effort = Column(_string(100), nullable=True)
    is_default = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)
    created_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), onupdate=storage_now())
