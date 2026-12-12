"""Metadata types shared by PostgreSQL and Wodenbase's MySQL protocol."""
from datetime import timezone

from sqlalchemy import DateTime, JSON, Text, literal_column
from sqlalchemy.dialects.mysql import DATETIME, LONGTEXT
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.types import TypeDecorator


# Keep PostgreSQL's existing JSONB type and comparator behavior.
JSONDocument = JSONB().with_variant(JSON(), "mysql")
LargeText = Text().with_variant(LONGTEXT(), "mysql")
json_object_default = literal_column("('{}')")


class UTCDateTime(TypeDecorator):
    """Preserve PG timestamptz; round-trip MySQL DATETIME(6) as aware UTC."""

    impl = DateTime
    cache_ok = True

    def __init__(self, timezone=True):
        super().__init__(timezone=timezone)

    def load_dialect_impl(self, dialect):
        if dialect.name == "mysql":
            return dialect.type_descriptor(DATETIME(fsp=6))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value, dialect):
        if value is not None and dialect.name == "mysql":
            if value.tzinfo is not None:
                value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is not None and dialect.name == "mysql":
            return value.replace(tzinfo=timezone.utc)
        return value


class storage_now(FunctionElement):
    type = DateTime(timezone=True)
    inherit_cache = True


@compiles(storage_now)
def _storage_now(element, compiler, **kwargs):
    return "now()"


@compiles(storage_now, "mysql")
def _mysql_storage_now(element, compiler, **kwargs):
    return "CURRENT_TIMESTAMP(6)"
