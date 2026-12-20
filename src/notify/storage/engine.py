"""Database engine factories for supported storage backends."""

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from notify.storage.sql import create_sqlite_engine


def create_engine_for_url(url: str) -> Engine:
    """Create a configured engine for SQLite or PostgreSQL URLs."""
    if url.startswith("sqlite:"):
        return create_sqlite_engine(url)
    if url.startswith("postgresql+psycopg:"):
        return create_engine(
            url,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=5,
            pool_timeout=5,
            connect_args={"connect_timeout": 3},
        )
    raise ValueError("Unsupported database URL scheme")
