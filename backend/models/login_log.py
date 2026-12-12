from backend.storage_types import UTCDateTime, storage_now
from sqlalchemy import Column, Integer, String, Boolean
from sqlalchemy.orm import synonym
from backend.database import Base


class LoginLog(Base):
    __tablename__ = "login_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=False, index=True)
    logged_in_at = Column("logged_in_at", UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(String(500), nullable=True)
    is_success = Column("is_success", Boolean, nullable=False)
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), nullable=False)
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now(), nullable=False)
    login_time = synonym("logged_in_at")
    success = synonym("is_success")
