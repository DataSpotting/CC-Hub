"""Alembic environment.

Reads the connection string from app settings rather than alembic.ini so the
app and the migrations can never disagree about which database they mean.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.dialects.postgresql.base import ischema_names
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.pool import NullPool

from hub.core.vector import Vector
from hub.curator import models as curator_models  # noqa: F401  (registers its tables)
from hub.curator.database import Base as CuratorBase
from hub.posting import models  # noqa: F401  (import registers the models)
from hub.posting.config import settings
from hub.posting.database import Base

# Reflection names pgvector's type, so ``alembic check`` sees a vector column as one.
ischema_names["vector"] = Vector

config = context.config
# Doubled because alembic's config is a ConfigParser, which reads % as the start
# of an interpolation: a URL-escaped password (%40 for @) would not even load.
config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

#: Every part's tables, one database. Each part keeps its own declarative base
#: until the parts are merged; Alembic compares against all of them.
target_metadata = [Base.metadata, CuratorBase.metadata]


def run_migrations_offline() -> None:
    """Emit SQL to stdout without connecting."""
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
