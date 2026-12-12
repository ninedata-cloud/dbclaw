from backend.storage_types import UTCDateTime, storage_now
from sqlalchemy import Column, Integer, String

from backend.database import Base


class ChatEventDedup(Base):
    __tablename__ = "chat_event_dedup"

    id = Column(Integer, primary_key=True, autoincrement=True)
    channel_type = Column(String(50), nullable=False, index=True)
    external_event_id = Column(String(255), nullable=True, index=True)
    external_message_id = Column(String(255), nullable=True, index=True)
    event_type = Column(String(100), nullable=False, index=True)
    processed_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now())
    created_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), onupdate=storage_now())
