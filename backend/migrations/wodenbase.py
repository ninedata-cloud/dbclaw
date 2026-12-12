"""Current-schema Wodenbase initialization, separate from PostgreSQL upgrades."""
from sqlalchemy import inspect, select

from backend.database import Base, async_session, get_engine


async def validate_existing_schema():
    """Allow restart of the current schema; reject legacy schemas needing upgrades."""
    def validate(conn):
        inspector = inspect(conn)
        existing = set(inspector.get_table_names())
        for table in Base.metadata.sorted_tables:
            if table.name not in existing:
                continue
            actual = {column["name"] for column in inspector.get_columns(table.name)}
            missing = set(table.columns.keys()) - actual
            if missing:
                raise RuntimeError(
                    f"Wodenbase requires a fresh/current schema; {table.name} "
                    f"is missing columns: {', '.join(sorted(missing))}. "
                    "Automatic legacy-schema upgrades are not supported."
                )

    async with get_engine().connect() as conn:
        await conn.run_sync(validate)


async def seed_defaults():
    from backend.models.system_config import SystemConfig

    async with async_session() as db:
        for key, value, description in (
            ("i18n.default_locale", "zh-CN", "Default application locale"),
            ("i18n.default_timezone", "Asia/Shanghai", "Default application time zone"),
        ):
            existing = await db.scalar(select(SystemConfig).where(SystemConfig.key == key))
            if existing is None:
                db.add(SystemConfig(
                    key=key, value=value, value_type="string", description=description,
                    category="i18n", is_active=True, is_encrypted=False,
                ))
        await db.commit()
