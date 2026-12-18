"""Database engine + session plumbing.

The whole SQLite-vs-MySQL decision lives in ONE place: DATABASE_URL.
  sqlite:///./onetrip.db                                  -> zero-config dev
  mysql+pymysql://onetrip:onetrip@localhost:3306/onetrip  -> docker compose up -d

Models, queries, and routers are identical either way — that swappability
is what the ORM buys us.
"""

import os

from dotenv import load_dotenv
from sqlmodel import Session, SQLModel, create_engine

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./onetrip.db")


def engine_options(url: str) -> dict:
    """Connection settings for each kind of database.

    SQLite: FastAPI may touch a connection from several threads, so the
    same-thread check is off.
    A server (MySQL): it closes connections that sit idle past wait_timeout
    (8 hours by default), and the long-running worker would then fail its
    first query after a quiet night with "server has gone away".
    pool_pre_ping tests a connection before handing it out; pool_recycle
    retires connections well before the server would.
    """
    if url.startswith("sqlite"):
        return {"connect_args": {"check_same_thread": False}}
    return {"pool_pre_ping": True, "pool_recycle": 3600}


engine = create_engine(DATABASE_URL, echo=False, **engine_options(DATABASE_URL))


def init_db() -> None:
    """Create all tables. Fine for v1; swap for Alembic migrations later."""
    SQLModel.metadata.create_all(engine)


def get_session():
    """FastAPI dependency: one session per request."""
    with Session(engine) as session:
        yield session
