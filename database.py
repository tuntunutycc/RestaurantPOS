"""Database configuration and session management for the POS system."""

import os
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, event
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

APP_ROOT = Path(__file__).resolve().parent


def _resolve_sqlite_file_path(raw_path: str, *, base_dir: Path = APP_ROOT) -> Path:
    path = Path(raw_path)
    return path.resolve() if path.is_absolute() else (base_dir / path).resolve()


def resolve_database_url(
    raw_url: str | None = None,
    *,
    pos_db_path: str | None = None,
    base_dir: Path = APP_ROOT,
) -> str:
    """Resolve the database URL anchored at ``base_dir`` (never ``os.getcwd()``)."""
    candidate_url = (raw_url or "").strip()
    if candidate_url:
        if not candidate_url.startswith("sqlite"):
            return candidate_url
        if ":memory:" in candidate_url or "mode=memory" in candidate_url:
            return candidate_url
        if "///" not in candidate_url:
            return candidate_url
        prefix, remainder = candidate_url.split("///", 1)
        path_part, sep, query_part = remainder.partition("?")
        if not path_part:
            return candidate_url
        resolved = _resolve_sqlite_file_path(path_part, base_dir=base_dir)
        suffix = f"{sep}{query_part}" if sep else ""
        return f"{prefix}///{resolved.as_posix()}{suffix}"

    candidate_path = (pos_db_path or "").strip()
    if candidate_path:
        resolved = _resolve_sqlite_file_path(candidate_path, base_dir=base_dir)
        return f"sqlite:///{resolved.as_posix()}"

    resolved = (base_dir / "pos.db").resolve()
    return f"sqlite:///{resolved.as_posix()}"


def resolve_sqlite_db_path(
    database_url: str | None = None,
    *,
    base_dir: Path = APP_ROOT,
) -> Path | None:
    """Return the resolved SQLite file Path for ``database_url`` (None for :memory:/non-SQLite)."""
    url = (database_url if database_url is not None else DATABASE_URL).strip()
    if not url.startswith("sqlite") or ":memory:" in url or "mode=memory" in url:
        return None
    if "///" not in url:
        return None
    remainder = url.split("///", 1)[1]
    path_part = remainder.split("?", 1)[0].strip()
    if not path_part:
        return None
    return _resolve_sqlite_file_path(path_part, base_dir=base_dir)


# Preserve explicit process env vars over .env (e.g., when tests or deployments
# pass POS_DB_PATH or DATABASE_URL explicitly into the environment).
_env_db_url = os.environ.get("DATABASE_URL")
_env_pos_db_path = os.environ.get("POS_DB_PATH")
load_dotenv(APP_ROOT / ".env", override=False)

if _env_db_url and _env_db_url.strip():
    DATABASE_URL = resolve_database_url(_env_db_url)
elif _env_pos_db_path and _env_pos_db_path.strip():
    DATABASE_URL = resolve_database_url(None, pos_db_path=_env_pos_db_path)
else:
    DATABASE_URL = resolve_database_url(
        os.getenv("DATABASE_URL"),
        pos_db_path=os.getenv("POS_DB_PATH"),
    )

# SQLite requires check_same_thread=False for FastAPI's async request handling.
# WAL + synchronous=FULL + busy_timeout + NullPool provide power-loss durability
# while minimizing "database is locked" under concurrent waiter/cashier/report load.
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
        cur.execute("PRAGMA synchronous=FULL")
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
