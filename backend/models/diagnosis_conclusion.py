from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now
from sqlalchemy import Column, Integer, String, Boolean, Numeric, Index
from backend.database import Base


class DiagnosisConclusion(Base):
    """Structured diagnosis conclusion for sessions"""
    __tablename__ = "diagnosis_conclusion"
    __table_args__ = (
        Index('idx_diagnosis_conclusion_session_updated_at_id', 'session_id', 'updated_at', 'id'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, nullable=False, index=True)
    datasource_id = Column(Integer, nullable=True)
    run_id = Column(String(64), nullable=True, index=True)
    summary = Column(LargeText, nullable=True)
    confidence = Column(Numeric(22, 4), nullable=True)
    final_markdown = Column(LargeText, nullable=True)

    # Structured findings
    findings = Column(JSONDocument, nullable=True)  # [{severity, category, description, suggestion}]
    action_items = Column(JSONDocument, nullable=True)  # [{title, priority, description}]
    evidence_refs = Column(JSONDocument, nullable=True)  # [{type, ref, title, detail}]
    knowledge_refs = Column(JSONDocument, nullable=True)  # [{document_id, title}]

    resolved = Column(Boolean, default=False)
    resolved_at = Column(UTCDateTime(timezone=True), nullable=True)
    resolved_by = Column(Integer, nullable=True)

    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now())
