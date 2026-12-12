from backend.storage_types import UTCDateTime, LargeText, storage_now
from sqlalchemy import Column, Integer, String, Boolean
from backend.database import Base


class SystemConfig(Base):
    __tablename__ = "system_config"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String(100), unique=True, nullable=False, index=True)
    value = Column(LargeText)
    value_type = Column(String(20), nullable=False)
    description = Column(LargeText)
    category = Column(String(50), index=True)
    is_active = Column(Boolean, default=True)
    is_encrypted = Column(Boolean, default=False)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now())
