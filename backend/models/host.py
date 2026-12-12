from backend.storage_types import UTCDateTime, JSONDocument, LargeText, storage_now
from sqlalchemy import Column, Integer, String
from backend.database import Base
from backend.models.soft_delete import SoftDeleteMixin


class Host(SoftDeleteMixin, Base):
    __tablename__ = "host"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    host = Column(String(255), nullable=False)
    port = Column(Integer, default=22)
    username = Column(String(100), nullable=False)
    auth_type = Column(String(20), default="password")  # password, key, or agent
    password_encrypted = Column(LargeText, nullable=True)
    private_key_encrypted = Column(LargeText, nullable=True)
    os_version = Column(String(255), nullable=True)  # 操作系统版本信息
    config_data = Column(JSONDocument, nullable=True)  # 主机配置信息缓存
    config_collected_at = Column(UTCDateTime(timezone=True), nullable=True)  # 配置采集时间
    created_at = Column(UTCDateTime(timezone=True), server_default=storage_now())
    updated_at = Column(UTCDateTime(timezone=True), server_default=storage_now(), onupdate=storage_now())
