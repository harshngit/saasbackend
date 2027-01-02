"""Alembic migration environment.

Deliberately reuses the running application's own database configuration and
model metadata rather than duplicating either:

- The connection URL comes from app.core.config.settings.sqlalchemy_database_url
  — the exact same normalized URL (postgres:// -> postgresql+psycopg://, etc.)
  the FastAPI app itself connects with. There is no second place a database
  URL is configured.
- target_metadata comes from app.core.database.Base.metadata, populated by
  importing app.models (which imports every model module) — the same
  metadata Base.metadata.create_all() already uses at application startup.
  Autogenerate therefore sees the real, live set of models, not a stale copy.
- In online mode this reuses app.core.database.engine directly (the same
  engine instance/pool config the app process itself uses — same
  pool_pre_ping, same SQLite check_same_thread handling) instead of building
  a second engine from alembic.ini.
"""

import logging
import os
import re
from logging.config import fileConfig

from alembic import context

from app.core.config import settings
from app.core.database import Base, engine
import app.models  # noqa: F401  -- imports every model module, registering it on Base.metadata

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# The single source of truth for both the URL and the schema — see the
# module docstring above.
#
# set_main_option() hands the value to configparser, which treats a bare `%`
# as interpolation syntax and raises ValueError: invalid interpolation syntax.
# A PlanetScale-style URL (sslmode=verify-full&sslrootcert=system) gets its
# sslrootcert rewritten to certifi.where() and then urlencode()'d by
# Settings.sqlalchemy_database_url, which always percent-encodes that path
# (%2F on Linux, %3A%5C on Windows) — so the raw value must never be passed
# here directly. `%%` is configparser's own escape for a literal `%`; this
# does not change the URL itself, only how this one call stores it, and
# get_main_option() reads back the exact original value. The engine
# (app/core/database.py) is built from settings.sqlalchemy_database_url
# directly and never goes through configparser, so it is unaffected either
# way.
config.set_main_option(
    "sqlalchemy.url",
    settings.sqlalchemy_database_url.replace("%", "%%"),
)
target_metadata = Base.metadata

# ---------------------------------------------------------------------------
# Migration timeouts (PostgreSQL only)
#
# ALTER TABLE needs an ACCESS EXCLUSIVE lock. One open transaction on that table would make the
# migration wait forever, and every app query queued behind it would wait too. lock_timeout makes
# the migration give up instead; statement_timeout stops one runaway statement.
#
# Both are set with SET LOCAL, so they last only for the migration transaction: never for the
# database, the role or other sessions (also safe through a transaction-mode pooler). A migration
# that uses autocommit_block() commits that transaction, so statements after it run without these
# timeouts.
#
# Override with the env vars MIGRATION_LOCK_TIMEOUT / MIGRATION_STATEMENT_TIMEOUT: a positive
# integer (milliseconds) or a Postgres duration such as 500ms, 5s, 2min, 1h. Anything else logs a
# warning and the default is used. These are read from the process environment only, not .env.
# ---------------------------------------------------------------------------
_log = logging.getLogger("alembic.env")
_DEFAULT_LOCK_TIMEOUT = "5s"
_DEFAULT_STATEMENT_TIMEOUT = "60s"
_TIMEOUT_RE = re.compile(r"([1-9][0-9]{0,9})\s*(us|ms|s|min|h|d)?")
_UNIT_MS = {"us": 0.001, "ms": 1, None: 1, "s": 1000, "min": 60_000, "h": 3_600_000, "d": 86_400_000}
_MAX_TIMEOUT_MS = 2_147_483_647  # Postgres' upper limit for both settings


def _timeout_setting(name: str, default: str) -> str:
    """Value of env var `name` as a safe Postgres duration, or `default` (warning) if invalid."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip()
    match = _TIMEOUT_RE.fullmatch(value)
    if match:
        ms = int(match.group(1)) * _UNIT_MS[match.group(2)]
        if 1 <= ms <= _MAX_TIMEOUT_MS:
            return value
    _log.warning(
        "%s=%r is not a positive integer (ms) or a Postgres duration like 5s / 2min "
        "(at least 1ms, at most about 24 days); using the default %s.",
        name, value[:40], default,
    )
    return default


def _apply_migration_timeouts(connection) -> None:
    """SET LOCAL lock_timeout / statement_timeout on PostgreSQL; does nothing on any other database."""
    if connection.dialect.name != "postgresql":
        return
    lock = _timeout_setting("MIGRATION_LOCK_TIMEOUT", _DEFAULT_LOCK_TIMEOUT)
    statement = _timeout_setting("MIGRATION_STATEMENT_TIMEOUT", _DEFAULT_STATEMENT_TIMEOUT)
    # Values are validated by _TIMEOUT_RE above (digits, optional space, unit), so quoting is safe.
    connection.exec_driver_sql(f"SET LOCAL lock_timeout = '{lock}'")
    connection.exec_driver_sql(f"SET LOCAL statement_timeout = '{statement}'")
    _log.info("Migration timeouts: lock_timeout=%s, statement_timeout=%s (this transaction only)",
              lock, statement)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode, against the application's own engine."""
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            # Detect column type changes too, not just add/drop — useful given
            # this project's history of type-widening migrations
            # (relax_not_null_columns / widen_columns_to_text in
            # app/core/database.py) landing as hand-written ALTERs before
            # Alembic existed.
            compare_type=True,
        )

        with context.begin_transaction():
            _apply_migration_timeouts(connection)
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
