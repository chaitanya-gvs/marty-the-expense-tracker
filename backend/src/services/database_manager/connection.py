from __future__ import annotations

import os
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from src.utils.settings import get_settings


class Base(DeclarativeBase):
    """Base class for all database models"""
    pass


# Global variables for engine and session factory
_engine: Optional[AsyncEngine] = None
_session_factory: Optional[async_sessionmaker[AsyncSession]] = None


def get_engine() -> AsyncEngine:
    """Get or create the database engine"""
    global _engine, _session_factory
    
    if _engine is None:
        settings = get_settings()
        server_settings: dict = {
            "application_name": "expense_tracker",
            "jit": "off",  # Disable JIT compilation to avoid cached statement issues
        }
        # Smoke-test mode: redirect all unqualified table references to test_env schema.
        # Set TEST_MODE=true in the process environment before importing app modules.
        if os.getenv("TEST_MODE", "").lower() == "true":
            server_settings["search_path"] = "test_env,public"

        _engine = create_async_engine(
            settings.DATABASE_URL,
            echo=False,  # Set to True for SQL query logging
            hide_parameters=True,  # SQL errors must not print stored passwords
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=20,
            # Add connection arguments to handle cached statement invalidation
            connect_args={
                "server_settings": server_settings,
                "prepared_statement_cache_size": 0,  # Disable prepared statement caching
                "command_timeout": 60
            }
        )
        _session_factory = async_sessionmaker(
            bind=_engine,
            expire_on_commit=False,
            class_=AsyncSession
        )
    
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Get the session factory for creating database sessions."""
    if _session_factory is None:
        get_engine()
    if _session_factory is None:
        raise RuntimeError("Session factory could not be initialized")
    return _session_factory


async def close_engine():
    """Close the database engine and clean up resources"""
    global _engine, _session_factory
    
    if _engine:
        await _engine.dispose()
        _engine = None
        _session_factory = None


async def refresh_connection_pool():
    """Refresh the connection pool to clear cached statements"""
    global _engine, _session_factory
    
    if _engine:
        # Dispose of the current engine to clear all cached statements
        await _engine.dispose()
        _engine = None
        _session_factory = None
        
        # Recreate the engine with fresh connections
        get_engine()


async def get_db_session():
    """FastAPI dependency that yields a managed database session."""
    session_factory = get_session_factory()
    async with session_factory() as session:
        yield session


