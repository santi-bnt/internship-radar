"""Safe database startup for empty and already-migrated databases."""
from sqlalchemy import inspect

from app.core.config import settings
from app.db.init_db import init_db
from app.db.session import engine


def verify_migrated_database_for_automation() -> bool:
    """Validate an existing versioned schema without ever initializing it."""
    tables = set(inspect(engine).get_table_names())
    if not tables or "alembic_version" not in tables:
        raise RuntimeError("Automation requires an existing Alembic database; init_db is disabled")
    from app.jobs.prepare_database import _verify_model_schema

    _verify_model_schema()
    return True


def prepare_database_for_runtime() -> bool:
    """Initialize only an empty database; verify an existing Alembic DB read-only.

    Returns True when the database was empty and initialized. Existing databases
    are never sent through legacy backfills or seed routines during process start.
    """
    from app.jobs.prepare_database import _verify_model_schema

    if settings.environment.strip().lower() in {"prod", "production"} and engine.dialect.name != "postgresql":
        raise RuntimeError("Production runtime requires Neon/PostgreSQL; local SQLite is development/test only")

    tables = set(inspect(engine).get_table_names())
    if not tables:
        init_db()
        return True
    if "alembic_version" not in tables:
        if settings.environment.strip().lower() == "test":
            init_db()
            return True
        raise RuntimeError(
            "The existing database has no Alembic revision; use the reviewed transfer workflow."
        )
    _verify_model_schema()
    return False
