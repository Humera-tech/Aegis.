"""Database connection (SQLite by default; any SQLAlchemy URL via DATABASE_URL). Tables are created
at application startup (Database.create_tables)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from aegis.pipeline.config import resolve_database_url


class Base(DeclarativeBase):
    pass


class Database:
    def __init__(self, url: str):
        self.url = resolve_database_url(url)
        sqlite = self.url.startswith("sqlite")
        # check_same_thread=False: simulation runs write their results from a worker thread.
        self.engine = create_engine(self.url, connect_args={"check_same_thread": False} if sqlite else {})
        if sqlite:
            @event.listens_for(self.engine, "connect")
            def _pragmas(dbapi_conn, _):  # foreign keys on; WAL lets the WebSocket read while a run writes
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA journal_mode=WAL")
                cur.close()
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)

    def create_tables(self) -> None:
        from api.db import models  # noqa: F401  (registers the tables)

        Base.metadata.create_all(self.engine)

    @contextmanager
    def session(self) -> Iterator[Session]:
        s = self._sessions()
        try:
            yield s
            s.commit()
        except BaseException:
            s.rollback()
            raise
        finally:
            s.close()

    def dispose(self) -> None:
        self.engine.dispose()
