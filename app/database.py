import os
from pathlib import Path

from dotenv import load_dotenv
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL, Connection, Engine, Inspector, make_url
from sqlalchemy.engine.interfaces import ReflectedForeignKeyConstraint
from sqlalchemy.exc import ArgumentError
from sqlalchemy.schema import AddConstraint

from app.models import (
    AI_PENDING_ACTIONS,
    CATEGORIES,
    CATEGORY_NAME_MAX_LENGTH,
    CATEGORY_OWNER_FOREIGN_KEY,
    CATEGORY_OWNER_UNIQUE,
    DATABASE_SCHEMA,
    INCOME_CATEGORY_OWNER_FOREIGN_KEY,
    INCOMES,
    METADATA,
    TRANSACTIONS,
)

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
DATABASE_URL_VARIABLE = "DATABASE_URL"
POSTGRESQL_DRIVER = "postgresql+psycopg"
LIBPQ_POSTGRES_DRIVER = "postgresql"  # Scheme required by psycopg ConnectionPool.
CONNECTION_TIMEOUT_SECONDS = 10
LANGGRAPH_POOL_MIN_SIZE = 1  # Keep Neon free-tier idle connections minimal.
LANGGRAPH_POOL_MAX_SIZE = 5


class DatabaseConfigurationError(ValueError):
    """The database configuration cannot be used without exposing its value."""


def create_database_engine() -> Engine:
    """Create the SQLAlchemy engine connected to Neon PostgreSQL."""
    connection_url = _parse_postgres_url()
    return create_engine(
        url=connection_url.set(drivername=POSTGRESQL_DRIVER),
        connect_args={"connect_timeout": CONNECTION_TIMEOUT_SECONDS},
        pool_pre_ping=True,
        hide_parameters=True,
    )


def load_postgres_connection_string() -> str:
    """Return a normalized psycopg PostgreSQL URI from DATABASE_URL."""
    connection_url = _parse_postgres_url()
    return connection_url.set(drivername=LIBPQ_POSTGRES_DRIVER).render_as_string(
        hide_password=False,
    )


def create_langgraph_postgres_pool() -> ConnectionPool:
    """Create a psycopg ConnectionPool configured for Neon DB and LangGraph PostgresSaver."""
    conninfo = load_postgres_connection_string()
    return ConnectionPool(
        conninfo=conninfo,
        min_size=LANGGRAPH_POOL_MIN_SIZE,
        max_size=LANGGRAPH_POOL_MAX_SIZE,
        check=ConnectionPool.check_connection,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "connect_timeout": CONNECTION_TIMEOUT_SECONDS,
        },
        open=False,
    )


def _parse_postgres_url() -> URL:
    load_dotenv(dotenv_path=ENV_PATH)
    database_url = os.getenv(DATABASE_URL_VARIABLE, "").strip()
    if not database_url:
        raise DatabaseConfigurationError("Set DATABASE_URL in the environment or .env.")

    try:
        connection_url: URL = make_url(database_url)
    except (ArgumentError, ValueError):
        raise DatabaseConfigurationError(
            "DATABASE_URL has an invalid format.",
        ) from None

    is_postgresql = connection_url.get_backend_name() in {"postgres", "postgresql"}
    if not is_postgresql:
        raise DatabaseConfigurationError("DATABASE_URL must point to PostgreSQL.")
    return connection_url


def initialize_database(engine: Engine) -> None:
    """Create missing tables and add the diagram's category ownership constraints."""
    with engine.begin() as connection:
        METADATA.create_all(bind=connection)
        inspector = inspect(connection)
        category_constraints = inspector.get_unique_constraints(
            table_name=CATEGORIES.name,
            schema=DATABASE_SCHEMA,
        )
        has_owner_unique = any(
            constraint["column_names"] == ["id", "user_id"]
            for constraint in category_constraints
        )
        if not has_owner_unique:
            connection.execute(
                AddConstraint(
                    element=CATEGORY_OWNER_UNIQUE,
                    isolate_from_table=False,
                ),
            )

        transaction_foreign_keys = inspector.get_foreign_keys(
            table_name=TRANSACTIONS.name,
            schema=DATABASE_SCHEMA,
        )
        has_owner_foreign_key = any(
            _is_category_owner_foreign_key(foreign_key)
            for foreign_key in transaction_foreign_keys
        )
        if not has_owner_foreign_key:
            connection.execute(
                AddConstraint(
                    element=CATEGORY_OWNER_FOREIGN_KEY,
                    isolate_from_table=False,
                ),
            )

        income_foreign_keys = inspector.get_foreign_keys(
            table_name=INCOMES.name,
            schema=DATABASE_SCHEMA,
        )
        has_income_owner_foreign_key = any(
            _is_category_owner_foreign_key(foreign_key)
            for foreign_key in income_foreign_keys
        )
        if not has_income_owner_foreign_key:
            connection.execute(
                AddConstraint(
                    element=INCOME_CATEGORY_OWNER_FOREIGN_KEY,
                    isolate_from_table=False,
                ),
            )

        income_columns = {
            column["name"]
            for column in inspector.get_columns(
                table_name=INCOMES.name,
                schema=DATABASE_SCHEMA,
            )
        }
        has_income_description = "description" in income_columns
        if not has_income_description:
            connection.execute(
                text(
                    "ALTER TABLE public.incomes "
                    "ADD COLUMN IF NOT EXISTS description VARCHAR(255)",
                ),
            )

        _migrate_pending_actions_table(
            connection=connection,
            inspector=inspector,
        )


def _migrate_pending_actions_table(
    *,
    connection: Connection,
    inspector: Inspector,
) -> None:
    """Idempotently add update-category columns and relax nullable draft fields."""
    columns_by_name = {
        str(column["name"]): column
        for column in inspector.get_columns(
            table_name=AI_PENDING_ACTIONS.name,
            schema=DATABASE_SCHEMA,
        )
    }
    if "target_transaction_id" not in columns_by_name:
        connection.execute(
            text(
                f"ALTER TABLE {DATABASE_SCHEMA}.{AI_PENDING_ACTIONS.name} "
                "ADD COLUMN IF NOT EXISTS target_transaction_id BIGINT",
            ),
        )
    if "old_category_name" not in columns_by_name:
        connection.execute(
            text(
                f"ALTER TABLE {DATABASE_SCHEMA}.{AI_PENDING_ACTIONS.name} "
                f"ADD COLUMN IF NOT EXISTS old_category_name VARCHAR({CATEGORY_NAME_MAX_LENGTH})",
            ),
        )
    if "new_category_name" not in columns_by_name:
        connection.execute(
            text(
                f"ALTER TABLE {DATABASE_SCHEMA}.{AI_PENDING_ACTIONS.name} "
                f"ADD COLUMN IF NOT EXISTS new_category_name VARCHAR({CATEGORY_NAME_MAX_LENGTH})",
            ),
        )

    for nullable_column in ("amount", "category_name", "transaction_date"):
        column_meta = columns_by_name.get(nullable_column)
        if column_meta is not None and not column_meta.get("nullable", True):
            connection.execute(
                text(
                    f"ALTER TABLE {DATABASE_SCHEMA}.{AI_PENDING_ACTIONS.name} "
                    f"ALTER COLUMN {nullable_column} DROP NOT NULL",
                ),
            )


def _is_category_owner_foreign_key(
    foreign_key: ReflectedForeignKeyConstraint,
) -> bool:
    has_source_columns = foreign_key["constrained_columns"] == [
        "category_id",
        "user_id",
    ]
    has_category_table = foreign_key["referred_table"] == CATEGORIES.name
    has_category_schema = foreign_key["referred_schema"] in {None, DATABASE_SCHEMA}
    has_owner_columns = foreign_key["referred_columns"] == ["id", "user_id"]
    return all(
        (
            has_source_columns,
            has_category_table,
            has_category_schema,
            has_owner_columns,
        ),
    )
