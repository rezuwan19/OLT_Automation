"""Sync and async SQLAlchemy 2.0 engine and session management."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker

from olt_auto.config import settings
from olt_auto.db.models import Base


def to_sync_url(database_url: str) -> str:
    """Normalize a database URL to a synchronous SQLAlchemy driver URL."""
    if database_url.startswith("sqlite+aiosqlite://"):
        return database_url.replace("sqlite+aiosqlite://", "sqlite://", 1)
    if database_url.startswith("postgresql+asyncpg://"):
        return database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    if database_url.startswith("postgres://"):
        return database_url.replace("postgres://", "postgresql://", 1)
    return database_url


def to_async_url(database_url: str) -> str:
    """Normalize a database URL to an asynchronous SQLAlchemy driver URL."""
    if database_url.startswith("sqlite://") and not database_url.startswith("sqlite+aiosqlite://"):
        return database_url.replace("sqlite://", "sqlite+aiosqlite://", 1)
    if database_url.startswith("postgresql://"):
        return database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    if database_url.startswith("postgres://"):
        return database_url.replace("postgres://", "postgresql+asyncpg://", 1)
    if database_url.startswith("postgresql+psycopg2://"):
        return database_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
    if database_url.startswith("postgresql+psycopg://"):
        return database_url.replace("postgresql+psycopg://", "postgresql+asyncpg://", 1)
    return database_url


def _attach_sqlite_foreign_keys_pragma(engine: Engine) -> None:
    """Enable SQLite foreign key enforcement on every connection."""
    if engine.dialect.name != "sqlite":
        return

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def create_sync_engine_from_url(database_url: str | None = None) -> Engine:
    """Create a synchronous SQLAlchemy engine."""
    url = to_sync_url(database_url or settings.database_url)
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    engine = create_engine(url, echo=False, future=True, connect_args=connect_args)
    _attach_sqlite_foreign_keys_pragma(engine)
    return engine


def create_async_engine_from_url(database_url: str | None = None) -> AsyncEngine:
    """Create an asynchronous SQLAlchemy engine."""
    url = to_async_url(database_url or settings.database_url)
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    engine = create_async_engine(url, echo=False, future=True, connect_args=connect_args)
    _attach_sqlite_foreign_keys_pragma(engine.sync_engine)
    return engine


sync_engine: Engine = create_sync_engine_from_url()
SyncSessionLocal = sessionmaker(bind=sync_engine, autoflush=False, expire_on_commit=False)

_async_engine: AsyncEngine | None = None
_async_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_async_engine() -> AsyncEngine:
    """Return the shared async engine, initializing it lazily."""
    global _async_engine
    if _async_engine is None:
        _async_engine = create_async_engine_from_url()
    return _async_engine


def get_async_sessionmaker() -> async_sessionmaker[AsyncSession]:
    """Return the shared async sessionmaker, initializing it lazily."""
    global _async_session_factory
    if _async_session_factory is None:
        _async_session_factory = async_sessionmaker(
            bind=get_async_engine(),
            class_=AsyncSession,
            autoflush=False,
            expire_on_commit=False,
        )
    return _async_session_factory


@contextmanager
def get_sync_session() -> Generator[Session, None, None]:
    """Provide a transactional synchronous database session."""
    session = SyncSessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding an async database session."""
    session_factory = get_async_sessionmaker()
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def async_session_scope() -> AsyncGenerator[AsyncSession, None]:
    """Async context manager for background services and scripts."""
    session_factory = get_async_sessionmaker()
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def init_db_sync(engine: Engine | None = None) -> None:
    """Create all tables synchronously."""
    Base.metadata.create_all(bind=engine or sync_engine)


async def init_db_async(engine: AsyncEngine | None = None) -> None:
    """Create all tables asynchronously."""
    target = engine or get_async_engine()
    async with target.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
