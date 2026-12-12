from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now
from sqlalchemy import Column, Integer, String, Boolean
from sqlalchemy.orm import synonym
from backend.database import Base
from backend.models.soft_delete import SoftDeleteMixin


class AlertSubscription(SoftDeleteMixin, Base):
    __tablename__ = "alert_subscription"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    datasource_ids = Column(JSONDocument, nullable=False, default=list)  # empty = all datasource
    severity_levels = Column(JSONDocument, nullable=False, default=list)  # empty = all severities
    time_ranges = Column(JSONDocument, nullable=False, default=list)  # empty = 24/7
    integration_targets = Column(JSONDocument, nullable=False, default=list)
    is_enabled = Column("is_enabled", Boolean, nullable=False, default=True, index=True)
    aggregation_script = Column(LargeText, nullable=True)
    locale = Column(String(35), nullable=True)
    timezone = Column(String(64), nullable=True)
    created_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), onupdate=storage_now())
    enabled = synonym("is_enabled")
