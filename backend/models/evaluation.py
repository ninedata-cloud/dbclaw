from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now
from sqlalchemy import Column, Integer, String, Numeric

from backend.database import Base


class EvalSuite(Base):
    """A named collection of evaluation cases."""
    __tablename__ = "eval_suite"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), nullable=False)
    description = Column(LargeText, nullable=True)
    case_ids = Column(JSONDocument, nullable=False, default=list)
    is_builtin = Column(String(8), nullable=False, default="no")
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now(), nullable=False)


class EvalRun(Base):
    """A single execution of a suite against a model."""
    __tablename__ = "eval_run"

    id = Column(Integer, primary_key=True, autoincrement=True)
    suite_id = Column(Integer, nullable=True, index=True)
    suite_name = Column(String(120), nullable=True)
    ai_model_id = Column(Integer, nullable=True)
    ai_model_name = Column(String(120), nullable=True)
    judge_model_id = Column(Integer, nullable=True)
    user_id = Column(Integer, nullable=True, index=True)
    status = Column(String(20), nullable=False, default="pending", index=True)
    total_cases = Column(Integer, nullable=False, default=0)
    completed_cases = Column(Integer, nullable=False, default=0)
    failed_cases = Column(Integer, nullable=False, default=0)
    total_score = Column(Numeric(10, 2), nullable=True)
    dimension_summary = Column(JSONDocument, nullable=True)
    error_message = Column(LargeText, nullable=True)
    started_at = Column(UTCDateTime(timezone=True), nullable=True)
    finished_at = Column(UTCDateTime(timezone=True), nullable=True)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False, index=True)


class EvalCaseResult(Base):
    """Per-case result inside a run."""
    __tablename__ = "eval_case_result"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, nullable=False, index=True)
    case_id = Column(String(120), nullable=False, index=True)
    case_title = Column(String(200), nullable=True)
    case_category = Column(String(60), nullable=True)
    session_id = Column(Integer, nullable=True, index=True)
    status = Column(String(20), nullable=False, default="pending")
    score = Column(Numeric(10, 2), nullable=True)
    dimension_scores = Column(JSONDocument, nullable=True)
    judge_feedback = Column(JSONDocument, nullable=True)
    tool_call_summary = Column(JSONDocument, nullable=True)
    conclusion_md = Column(LargeText, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    prompt_tokens = Column(Integer, nullable=True)
    completion_tokens = Column(Integer, nullable=True)
    total_tokens = Column(Integer, nullable=True)
    error_message = Column(LargeText, nullable=True)
    started_at = Column(UTCDateTime(timezone=True), nullable=True)
    finished_at = Column(UTCDateTime(timezone=True), nullable=True)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
