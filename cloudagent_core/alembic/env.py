"""
Alembic's entrypoint, wired for our async engine and for reading the DB
URL from environment/.env instead of a hardcoded string in alembic.ini.

Two run modes exist (both defined below, Alembic picks one automatically):
- "offline": generates the raw SQL for a migration without connecting to
  a database at all -- useful for review, not something we use day to day.
- "online": actually connects and applies/generates against a live DB --
  this is the one `alembic upgrade head` / `alembic revision --autogenerate`
  use in normal development.
"""

import asyncio
import re
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from cloudagent_core.db.models import Base
from cloudagent_core.settings import CoreSettings

# Alembic's own config object, populated from alembic.ini.
config = context.config

# Wires up Python's logging module per alembic.ini's [logger_*] sections
# -- this is what makes `alembic upgrade head` print readable progress
# instead of nothing.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# THE key line for autogeneration: this tells Alembic "compare the live
# database's schema against these model definitions" so
# `alembic revision --autogenerate` can compute the diff for you instead
# of you hand-writing every column change.
target_metadata = Base.metadata

# `events` and `tool_outputs` are HASH-partitioned (migration 54379e39ded1), so
# Postgres holds 16 real child tables each -- `events_p0`, `tool_outputs_p7` and
# so on. Those children are not in `Base.metadata`, and without this filter
# autogenerate reports every one of them as a table to DROP: a single
# `--autogenerate` would quietly produce a migration that destroys both tables.
#
# Their names are structural, not user data: `<parent>_p<n>` for every parent
# declared with `postgresql_partition_by`. Deriving the prefixes from the
# metadata rather than hardcoding them means adding a third partitioned table
# needs no change here.
_PARTITIONED_TABLES = tuple(
    name for name, table in Base.metadata.tables.items() if table.dialect_options["postgresql"].get("partition_by")
)
_PARTITION_RE = re.compile(rf"^({'|'.join(_PARTITIONED_TABLES)})_p\d+$") if _PARTITIONED_TABLES else None


def include_object(object_, name, type_, reflected, compare_to):
    if _PARTITION_RE is not None and name and _PARTITION_RE.match(name):
        return False
    # Indexes Postgres creates automatically on each partition carry the
    # child's name, so they are filtered by the same rule.
    if type_ == "index" and object_ is not None and getattr(object_, "table", None) is not None:
        if _PARTITION_RE is not None and _PARTITION_RE.match(object_.table.name):
            return False
    return True


def _get_database_url() -> str:
    # Reuses the exact same settings class the apps use, so there's no
    # second place a DB URL could be defined incorrectly.
    return CoreSettings().database_url  # type: ignore[call-arg]


def run_migrations_offline() -> None:
    context.configure(
        url=_get_database_url(),
        target_metadata=target_metadata,
        include_object=include_object,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, include_object=include_object)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    # `asyncpg` (our driver) only speaks async, so the engine here has to
    # be async too -- `connection.run_sync(...)` below is the bridge that
    # lets Alembic's fundamentally-synchronous migration machinery run
    # inside it.
    connectable: AsyncEngine = create_async_engine(
        _get_database_url(),
        poolclass=pool.NullPool,  # a short-lived migration run doesn't need connection pooling
    )

    async with connectable.connect() as connection:
        await connection.run_sync(_do_run_migrations)

    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
