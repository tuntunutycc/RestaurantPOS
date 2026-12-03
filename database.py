"""Database configuration and session management for the POS system."""

import os

from dotenv import load_dotenv
from sqlalchemy import create_engine, event
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./pos.db")

# SQLite requires check_same_thread=False for FastAPI's async request handling.
# WAL + busy_timeout + NullPool eliminate QueuePool starvation and reduce
# "database is locked" under concurrent waiter/cashier/report load.
connect_args = {}
engine_kwargs = {"echo": False}
_is_sqlite = DATABASE_URL.startswith("sqlite")
if _is_sqlite:
    connect_args = {"check_same_thread": False, "timeout": 30.0}
    if ":memory:" not in DATABASE_URL:
        engine_kwargs["poolclass"] = NullPool

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    **engine_kwargs,
)

if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_on_connect(dbapi_conn, _connection_record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA busy_timeout=8000")
        cur.execute("PRAGMA synchronous=NORMAL")
        mode_row = cur.execute("PRAGMA journal_mode").fetchone()
        if not mode_row or str(mode_row[0]).lower() != "wal":
            cur.execute("PRAGMA journal_mode=WAL")
        cur.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    """Dependency that yields a database session. Use with FastAPI's Depends()."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
