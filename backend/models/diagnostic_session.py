from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now
from sqlalchemy import BigInteger, Column, Integer, String, Boolean
from backend.database import Base
from backend.models.soft_delete import SoftDeleteMixin


class DiagnosticSession(SoftDeleteMixin, Base):
    __tablename__ = "diagnostic_session"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=True, index=True)
    datasource_id = Column(Integer, nullable=True)
    host_id = Column(Integer, nullable=True, index=True)
    ai_model_id = Column(Integer, nullable=True)
    title = Column(String(200), default="New Session")
    kb_ids = Column(JSONDocument, nullable=True)
    knowledge_snapshot = Column(JSONDocument, nullable=True)
    disabled_tools = Column(JSONDocument, nullable=True)
    skill_authorizations = Column(JSONDocument, nullable=True)
    is_hidden = Column(Boolean, default=False)  # System-created hidden sessions (e.g., auto-diagnosis)
    default_locale = Column(String(35), nullable=False, default="zh-CN", server_default="zh-CN")
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    total_tokens = Column(Integer, nullable=False, default=0)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now())


class ChatMessage(SoftDeleteMixin, Base):
    __tablename__ = "chat_message"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    session_id = Column(Integer, nullable=False, index=True)
    role = Column(String(20), nullable=False)  # user, assistant, tool_call, tool_result, approval_request, approval_response
    content = Column(LargeText, nullable=False)
    content_locale = Column(String(35), nullable=False, default="und", server_default="und")
    run_id = Column(String(64), nullable=True, index=True)
    render_segments = Column(JSONDocument, nullable=True)
    status = Column(String(32), nullable=True)
    tool_calls = Column(JSONDocument, nullable=True)
    tool_call_id = Column(String(100), nullable=True)
    attachments = Column(JSONDocument, nullable=True)  # List of attachment metadata
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    total_tokens = Column(Integer, nullable=False, default=0)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now())
