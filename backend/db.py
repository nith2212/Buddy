# Database setup: SQLAlchemy engine, session factory, declarative base, and FastAPI dependency.
# Defaults to SQLite locally. Set DATABASE_URL env var to switch to Postgres in production.

import os
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./buddy.db")

engine = create_engine(
    DATABASE_URL,
    # SQLite requires this flag when used with FastAPI's threaded request handling.
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
    # Check a saved connection is still alive before reusing it. Neon's free plan sleeps after a few idle
    # minutes and drops open connections; without this the next request fails on a dead one.
    pool_pre_ping=True,
)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_conn, _record):
        # SQLite ignores foreign keys unless asked; Postgres always enforces them.
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


# Columns added to a table that already existed in prod. create_all only creates missing TABLES, so each new
# column on an existing table is listed here and added at startup when it's missing. Each entry: (table, column,
# SQL type with a default, so existing rows get a value). Safe to run on every cold start and from two at once.
ADDED_COLUMNS = [
    ("device_tokens", "draws_buttons", "BOOLEAN NOT NULL DEFAULT false"),  # 2026-12-03, check-in buttons
]


def add_missing_columns(bind=None) -> list[str]:
    """Adds any ADDED_COLUMNS the database doesn't have yet; returns the ones it added."""
    bind = bind or engine
    insp = inspect(bind)
    added = []
    for table, column, ddl in ADDED_COLUMNS:
        if not insp.has_table(table) or column in {c["name"] for c in insp.get_columns(table)}:
            continue
        guard = "IF NOT EXISTS " if bind.dialect.name == "postgresql" else ""  # two cold starts may race here
        with bind.begin() as conn:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {guard}{column} {ddl}"))
        added.append(f"{table}.{column}")
    return added


def get_db():
    # FastAPI dependency — yields a DB session per request and closes it after.
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
