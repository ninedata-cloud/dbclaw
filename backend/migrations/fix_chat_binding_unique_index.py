"""Repair the legacy index whose COALESCE argument was a string literal."""
from sqlalchemy import text

from backend.database import get_engine


async def upgrade():
    async with get_engine().begin() as conn:
        definition = await conn.scalar(text("""
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'public'
              AND indexname = 'uq_chat_channel_binding_channel_chat_user'
        """))
        if definition and "coalesce('external_user_id'" not in definition.lower():
            return
        await conn.execute(text("DROP INDEX IF EXISTS uq_chat_channel_binding_channel_chat_user"))
        await conn.execute(text("""
            CREATE UNIQUE INDEX uq_chat_channel_binding_channel_chat_user
            ON chat_channel_binding (channel_type, external_chat_id, (COALESCE(external_user_id, '')))
        """))
