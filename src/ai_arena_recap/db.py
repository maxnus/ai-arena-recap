from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from ai_arena_recap.config import settings


def make_engine(url: str) -> Engine:
    """The app's engine: SQLite with a connection pool that never makes a caller wait.

    SQLAlchemy caps a pool at 15 connections by default and makes the next
    caller wait 30s for one. Here that wait can deadlock the site: the sync and
    the season middleware query on the event loop, and a request needs the event
    loop to finish and give its connection back. So a full pool froze every
    page, static files included, for half an hour on 2027-01-01. A SQLite
    connection is only an open file, so open extras instead (``max_overflow=-1``);
    they are closed when returned, and ``pool_size`` still keeps a few warm."""
    return create_engine(
        url,
        echo=False,
        connect_args={"check_same_thread": False, "timeout": 30},
        max_overflow=-1,
    )


engine = make_engine(settings.database_url)


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def init_db() -> None:
    # Importing models registers the tables on SQLModel.metadata.
    from ai_arena_recap import models  # noqa: F401

    SQLModel.metadata.create_all(engine)
    _apply_lightweight_migrations()


def _apply_lightweight_migrations() -> None:
    """Add columns that exist on the SQLModel models but not on the live tables.

    SQLModel.create_all only creates *missing tables*, not missing columns.
    Rather than pulling in Alembic for the MVP we just ALTER TABLE on demand.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    if "bot" not in inspector.get_table_names():
        return
    columns = {c["name"] for c in inspector.get_columns("bot")}
    if "bot_data_enabled" not in columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE bot ADD COLUMN bot_data_enabled BOOLEAN"))
    if "bot_zip_updated" not in columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE bot ADD COLUMN bot_zip_updated DATETIME"))
    if "round" in inspector.get_table_names():
        if "tags_synced" not in {c["name"] for c in inspector.get_columns("round")}:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE round ADD COLUMN tags_synced DATETIME"))


@contextmanager
def get_session() -> Iterator[Session]:
    with Session(engine) as session:
        yield session
