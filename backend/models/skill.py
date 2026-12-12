from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now, json_object_default
from sqlalchemy import Column, Integer, BigInteger, String, Boolean, CheckConstraint, UniqueConstraint, Index

from backend.database import Base


class Skill(Base):
    __tablename__ = "skill"

    id = Column(String(100), primary_key=True)
    name = Column(String(200), nullable=False)
    version = Column(String(20), nullable=False)
    author_id = Column(Integer, nullable=True)
    category = Column(String(50), nullable=True)
    description = Column(LargeText, nullable=True)
    content_locale = Column(String(35), nullable=False, default="und", server_default="und")
    i18n = Column(JSONDocument, nullable=False, default=dict, server_default=json_object_default)
    tags = Column(JSONDocument, nullable=False, default=list)  # List of strings
    parameters = Column(JSONDocument, nullable=False, default=list)  # List of parameter definitions
    dependencies = Column(JSONDocument, nullable=False, default=list)  # List of dependency specifications
    permissions = Column(JSONDocument, nullable=False, default=list)  # List of required permissions
    timeout = Column(Integer, nullable=True)  # Execution timeout in seconds (optional)
    code = Column(LargeText, nullable=False)
    is_builtin = Column(Boolean, nullable=False, default=False)
    is_enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now(), nullable=False)


class SkillExecution(Base):
    __tablename__ = "skill_execution"
    __table_args__ = (
        Index('idx_skill_executions_skill_id_created_at', 'skill_id', 'created_at'),
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    skill_id = Column(String(100), nullable=False, index=True)
    session_id = Column(Integer, nullable=True)
    user_id = Column(Integer, nullable=True)
    parameters = Column(JSONDocument, nullable=True)
    result = Column(JSONDocument, nullable=True)
    error = Column(LargeText, nullable=True)
    execution_time_ms = Column(Integer, nullable=True)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False, index=True)
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now(), nullable=False)


class SkillRating(Base):
    __tablename__ = "skill_rating"
    __table_args__ = (
        UniqueConstraint("skill_id", "user_id", name="uq_skill_rating_skill_user"),
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    skill_id = Column(String(100), nullable=False, index=True)
    user_id = Column(Integer, nullable=False)
    rating = Column(Integer, CheckConstraint("rating >= 1 AND rating <= 5"), nullable=False)
    comment = Column(LargeText, nullable=True)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now(), nullable=False)
