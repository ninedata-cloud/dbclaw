from backend.storage_types import UTCDateTime, JSONDocument, storage_now
from sqlalchemy import Column, Integer, String, Index, column
from sqlalchemy.sql.expression import func as sql_func

from backend.database import Base


class ChatChannelBinding(Base):
    __tablename__ = "chat_channel_binding"
    __table_args__ = (
        Index(
            'uq_chat_channel_binding_channel_chat_user',
            'channel_type',
            'external_chat_id',
            sql_func.coalesce(column('external_user_id'), ''),
            unique=True
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    channel_type = Column(String(50), nullable=False, index=True)
    external_chat_id = Column(String(255), nullable=False, index=True)
    external_user_id = Column(String(255), nullable=True, index=True)
    session_id = Column(Integer, nullable=False, index=True)
    user_id = Column(Integer, nullable=True, index=True)
    integration_id = Column(Integer, nullable=True, index=True)
    default_datasource_id = Column(Integer, nullable=True)
    default_model_id = Column(Integer, nullable=True)
    kb_ids = Column(JSONDocument, nullable=True)
    disabled_tools = Column(JSONDocument, nullable=True)
    locale = Column(String(35), nullable=True)
    timezone = Column(String(64), nullable=True)
    last_message_at = Column(UTCDateTime(timezone=True), nullable=True)
    created_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), onupdate=storage_now())
