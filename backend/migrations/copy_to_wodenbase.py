"""Offline, verified copy of the current PostgreSQL metadata schema to Wodenbase.

This module never initializes application services, seeds data, or decrypts secrets.
The caller must stop all application writers for the duration of the migration.
"""
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json

from sqlalchemy import JSON, MetaData, Text, cast, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from backend.database import Base, metadata_connect_args
import backend.models  # noqa: F401


class MetadataCopyError(RuntimeError):
    """An operator-facing error containing no connection URLs or row values."""


def canonical(value):
    """Typed, deterministic values; tolerate JSON numeric formatting differences."""
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, (int, float, Decimal)):
        number = Decimal(str(value))
        if not number.is_finite():
            raise MetadataCopyError("Non-finite numbers cannot be migrated losslessly.")
        sign, digits, exponent = number.as_tuple()
        digits = list(digits)
        while digits and digits[-1] == 0:
            digits.pop()
            exponent += 1
        return ["number", sign if digits else 0, digits, exponent if digits else 0]
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise MetadataCopyError("A source timestamp has no timezone; upgrade the source schema first.")
        return ["datetime", value.astimezone(timezone.utc).isoformat(timespec="microseconds")]
    if isinstance(value, str):
        return ["string", value]
    if isinstance(value, dict):
        return ["object", [[key, canonical(item)] for key, item in sorted(value.items())]]
    if isinstance(value, (list, tuple)):
        return ["array", [canonical(item) for item in value]]
    raise MetadataCopyError("An unsupported value type was found in the metadata.")


class TableDigest:
    def __init__(self, table):
        self.rows = 0
        self.hash = hashlib.sha256()
        self.json_indices = [index for index, column in enumerate(table.columns) if isinstance(column.type, JSON)]
        self.add_bytes([table.name, list(table.columns.keys())])

    def add_bytes(self, value):
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.hash.update(len(encoded).to_bytes(8, "big"))
        self.hash.update(encoded)

    def add(self, row):
        values = list(row)
        for index in self.json_indices:
            if values[index] is not None:
                values[index] = json.loads(values[index], parse_float=Decimal)
        self.add_bytes(canonical(values))
        self.rows += 1

    def result(self):
        return {"rows": self.rows, "sha256": self.hash.hexdigest()}


def _read_statement(table):
    # Both SQL NULL and JSON null deserialize as None. Hash and copy their SQL
    # nullness separately so that a migration cannot silently conflate them.
    json_columns = [column for column in table.columns if isinstance(column.type, JSON)]
    # Read JSON as text to avoid rounding PostgreSQL JSONB numbers through a
    # Python float before the copy or verification even starts.
    columns = [cast(column, Text).label(column.name) if isinstance(column.type, JSON) else column
               for column in table.columns]
    return select(*columns, *(column.is_(None) for column in json_columns)).order_by(*table.primary_key)


async def _digest(conn, table, batch_size):
    digest = TableDigest(table)
    async with conn.stream(_read_statement(table), execution_options={"yield_per": batch_size}) as result:
        async for batch in result.partitions(batch_size):
            for row in batch:
                digest.add(row)
    return digest.result()


def _validate_source_schema(conn):
    inspector = inspect(conn)
    expected = set(Base.metadata.tables)
    actual = set(inspector.get_table_names())
    if actual != expected:
        raise MetadataCopyError(
            "Source tables do not match this DBClaw version. "
            f"Missing: {', '.join(sorted(expected - actual)) or 'none'}; "
            f"unmodeled: {', '.join(sorted(actual - expected)) or 'none'}."
        )
    for table in Base.metadata.sorted_tables:
        columns = {column["name"] for column in inspector.get_columns(table.name)}
        if columns != set(table.columns.keys()):
            raise MetadataCopyError(f"Source columns differ for {table.name}; upgrade the source with this DBClaw version first.")
        primary_key = inspector.get_pk_constraint(table.name)["constrained_columns"]
        if primary_key != list(table.primary_key.columns.keys()):
            raise MetadataCopyError(f"Source primary key differs for {table.name}.")


async def _preflight(source, target):
    rls_active = await source.scalar(text(
        "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') AND row_security_active(c.oid))"
    ))
    if rls_active:
        raise MetadataCopyError("Row-level security filters the source account; use an account that can read every row.")
    await source.run_sync(_validate_source_schema)
    version = await target.scalar(text("SELECT VERSION()"))
    comment = await target.scalar(text("SELECT @@version_comment"))
    if "wodenbase" not in f"{version} {comment}".lower():
        raise MetadataCopyError("The target must be Wodenbase.")
    collation = (await target.execute(text(
        "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME "
        "FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = DATABASE()"
    ))).one()
    if tuple(collation) != ("utf8mb4", "utf8mb4_0900_bin"):
        raise MetadataCopyError("Create the target database with CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin.")
    tables, views = await target.run_sync(lambda conn: (
        inspect(conn).get_table_names(), inspect(conn).get_view_names(),
    ))
    if tables or views:
        raise MetadataCopyError("The target database must contain no tables or views; existing data is never overwritten.")
    return version


def _write_tables():
    metadata = MetaData()
    for table in Base.metadata.sorted_tables:
        copy = table.to_metadata(metadata)
        for column in copy.columns:
            if isinstance(column.type, JSON):
                column.type = JSON(none_as_null=True)
    return metadata.tables


async def copy_metadata(source_url, target_url, *, copy=False, batch_size=500, progress=None):
    """Preflight only by default. Copy every table, then verify before and after commit.

    A failure rolls back data in the target transaction; MySQL DDL may remain.
    Retry in a new empty database. No cleanup/drop is ever performed here.
    """
    try:
        source_driver = make_url(source_url).drivername
        target_driver = make_url(target_url).drivername
    except Exception:
        raise MetadataCopyError("Invalid migration connection URL.") from None
    if source_driver != "postgresql+asyncpg" or target_driver != "mysql+aiomysql":
        raise MetadataCopyError("Use postgresql+asyncpg for the source and mysql+aiomysql for the target.")
    if not 1 <= batch_size <= 10000:
        raise MetadataCopyError("Batch size must be between 1 and 10000.")

    engines = []
    phase = "connecting"
    table_name = None
    try:
        for url in (source_url, target_url):
            engines.append(create_async_engine(
                url, connect_args=metadata_connect_args(url), pool_size=1, max_overflow=0,
                hide_parameters=True,
                # Copy JSON text verbatim; SQL NULL is handled by none_as_null.
                json_serializer=lambda value: "null" if value is None else value,
            ))
        async with engines[0].connect() as source, engines[1].connect() as target:
            await source.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
            async with source.begin():
                phase = "preflight"
                version = await _preflight(source, target)
                report = {"status": "checked", "target_version": version, "tables": {}}
                if not copy:
                    for table in Base.metadata.sorted_tables:
                        report["tables"][table.name] = {"rows": await source.scalar(select(func.count()).select_from(table))}
                    return report

                # Preflight opened a read transaction. DDL is outside the data
                # transaction because MySQL implicitly commits schema changes.
                await target.rollback()
                phase = "creating tables"
                async with target.begin():
                    await target.run_sync(Base.metadata.create_all)
                    await target.execute(text("SET SESSION sql_mode = 'STRICT_TRANS_TABLES,NO_AUTO_VALUE_ON_ZERO'"))
                write_tables = _write_tables()
                phase = "copying and verifying"
                async with target.begin():
                    for table in Base.metadata.sorted_tables:
                        table_name = table.name
                        digest = TableDigest(table)
                        json_names = [column.name for column in table.columns if isinstance(column.type, JSON)]
                        async with source.stream(_read_statement(table), execution_options={"yield_per": batch_size}) as result:
                            async for batch in result.partitions(batch_size):
                                values = []
                                for row in batch:
                                    digest.add(row)
                                    value = dict(zip(table.columns.keys(), row[:len(table.columns)]))
                                    for name, sql_null in zip(json_names, row[len(table.columns):]):
                                        if value[name] is None and not sql_null:
                                            value[name] = JSON.NULL
                                    values.append(value)
                                await target.execute(write_tables[table.name].insert(), values)
                        expected = digest.result()
                        actual = await _digest(target, table, batch_size)
                        if actual != expected:
                            raise MetadataCopyError(f"Verification failed for {table.name}; copied data was rolled back.")
                        report["tables"][table.name] = expected
                        if progress:
                            progress(table.name, expected["rows"])
                # Check committed data through a new connection, too. Do not
                # report success on an uncommitted read of our own writes alone.
                phase = "verifying committed data"
                await target.close()
                await engines[1].dispose()
                async with engines[1].connect() as committed:
                    for table in Base.metadata.sorted_tables:
                        table_name = table.name
                        if await _digest(committed, table, batch_size) != report["tables"][table.name]:
                            raise MetadataCopyError(f"Committed verification failed for {table.name}; do not switch DATABASE_URL.")
                report["status"] = "copied"
                return report
    except MetadataCopyError:
        raise
    except Exception as exc:
        # DBAPI exceptions may include SQL, credentials, documents, and bound
        # parameters. Emit only context that is safe for terminals/reports.
        location = f" ({table_name})" if table_name else ""
        raise MetadataCopyError(
            f"Metadata migration failed while {phase}{location}: {type(exc).__name__}. "
            "Do not switch DATABASE_URL. Retry with a new empty target after resolving the error."
        ) from None
    finally:
        for engine in engines:
            await engine.dispose()
