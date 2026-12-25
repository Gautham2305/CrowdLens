"""Async SQLAlchemy engines and tenant-isolated session helpers with PostgreSQL RLS."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal

from fastapi import Depends
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from backend.app.config import get_settings

_app_engine: AsyncEngine | None = None
_admin_engine: AsyncEngine | None = None
Service = Literal["auth", "billing", "platform"]
_service_engines: dict[str, AsyncEngine] = {}


class UnsafeDatabaseRole(RuntimeError):
    """The configured tenant connection would bypass database isolation."""


def _assert_restricted_connection(connection, record, proxy) -> None:
    """Fail closed on every pooled checkout, including after a role change."""
    cursor = connection.cursor()
    try:
        cursor.execute(
            "SELECT NOT rolsuper AND NOT rolbypassrls AND current_user = session_user "
            "AND current_setting('row_security') = 'on' "
            "FROM pg_catalog.pg_roles WHERE rolname = current_user"
        )
        if cursor.fetchone() != (True,):
            raise UnsafeDatabaseRole("Tenant connection must enforce row security.")
    finally:
        cursor.close()
        # Leave a fresh transaction for e.g. repeatable-read reconciliation.
        connection.rollback()


def get_app_engine() -> AsyncEngine:
    global _app_engine
    if _app_engine is None:
        settings = get_settings()
        _app_engine = create_async_engine(
            settings.database_url,
            pool_size=10,
            max_overflow=15,
            pool_pre_ping=True,
        )
        event.listen(_app_engine.sync_engine, "checkout", _assert_restricted_connection)
    return _app_engine


def get_admin_engine() -> AsyncEngine:
    global _admin_engine
    if _admin_engine is None:
        settings = get_settings()
        if settings.app_env == "production" and settings.service_role == "api":
            raise RuntimeError("The production API has no control-role access.")
        _admin_engine = create_async_engine(
            settings.database_admin_url,
            pool_size=5,
            max_overflow=5,
            pool_pre_ping=True,
        )
    return _admin_engine


def get_service_engine(service: Service) -> AsyncEngine:
    """Narrow request-path role. Only local development may fall back to the control role."""
    if service not in _service_engines:
        settings = get_settings()
        url = settings.service_database_url(service)
        if not url:
            return get_admin_engine()
        engine = create_async_engine(url, pool_size=3, max_overflow=5, pool_pre_ping=True)
        event.listen(engine.sync_engine, "checkout", _assert_restricted_connection)
        _service_engines[service] = engine
    return _service_engines[service]


def reset_engines() -> None:
    global _app_engine, _admin_engine
    _app_engine = None
    _admin_engine = None
    _service_engines.clear()


def _session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@asynccontextmanager
async def _transaction(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with _session_factory(engine)() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def get_admin_session() -> AsyncIterator[AsyncSession]:
    """Control session for the worker's queue, spend gateway and maintenance. Never used by a request handler."""
    async with _transaction(get_admin_engine()) as session:
        yield session


@asynccontextmanager
async def get_service_session(service: Service) -> AsyncIterator[AsyncSession]:
    """Cross-tenant work limited to one service's own tables, under row security."""
    async with _transaction(get_service_engine(service)) as session:
        yield session


@asynccontextmanager
async def get_tenant_session(org_id: uuid.UUID) -> AsyncIterator[AsyncSession]:
    """Tenant-scoped session executing under PostgreSQL RLS with app.current_org_id set."""
    factory = _session_factory(get_app_engine())
    async with factory() as session:
        try:
            await session.execute(
                text("SELECT set_config('app.current_org_id', :org_id, true)"),
                {"org_id": str(org_id)},
            )
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_db_dependency() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency returning an un-scoped app session (RLS blocks tenant rows until set_tenant)."""
    factory = _session_factory(get_app_engine())
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


# The transaction ends before the response leaves. See TENANT_DB.
PUBLIC_DB = Depends(get_db_dependency, scope="function")


async def database_now(db: AsyncSession) -> datetime:
    """Leases compare against one clock. A worker's own clock can be wrong."""
    return (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()


async def bind_session_tenant(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Bind current transaction to org_id for PostgreSQL Row-Level Security."""
    await session.execute(
        text("SELECT set_config('app.current_org_id', :org_id, true)"),
        {"org_id": str(org_id)},
    )
