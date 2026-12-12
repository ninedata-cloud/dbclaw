from backend.storage_types import UTCDateTime, LargeText, storage_now
from sqlalchemy import BigInteger, Column, Integer, String
from backend.database import Base


class AlertDeliveryLog(Base):
    __tablename__ = "alert_delivery_log"

    id = Column(BigInteger, primary_key=True, index=True)
    alert_id = Column(BigInteger, nullable=False, index=True)
    subscription_id = Column(Integer, nullable=False, index=True)
    integration_id = Column(Integer, nullable=True, index=True)
    target_id = Column(String(100), nullable=True, index=True)
    target_name = Column(String(255), nullable=True)
    channel = Column(String(100), nullable=False)  # integration:builtin_email, integration:builtin_dingtalk, etc.
    recipient = Column(String(255), nullable=False)
    status = Column(String(20), nullable=False, default="pending", index=True)  # pending, sent, failed
    error_message = Column(LargeText, nullable=True)
    rendered_locale = Column(String(35), nullable=True)
    rendered_timezone = Column(String(64), nullable=True)
    sent_at = Column(UTCDateTime(timezone=True), nullable=True)
    created_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), index=True)
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, server_default=storage_now(), onupdate=storage_now())
