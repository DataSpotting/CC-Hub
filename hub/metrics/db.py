"""Connections. The metrics app is the only writer to this database.

Two drivers on purpose: migrations are a short synchronous command-line step
(pymysql), while the web app and the pullers are async like the other two apps
(SQLAlchemy + asyncmy).
"""
from __future__ import annotations

import pymysql
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .config import Settings, get_settings


def connect(database: str | None = None, autocommit: bool = True, settings: Settings | None = None):
    s = settings or get_settings()
    return pymysql.connect(
        host=s.metrics_db_host,
        port=s.metrics_db_port,
        user=s.metrics_db_user,
        password=s.metrics_db_password,
        database=database if database is not None else s.metrics_db_name,
        charset="utf8mb4",
        autocommit=autocommit,
    )


def async_url(s: Settings) -> URL:
    # URL.create escapes the password; a string URL would not.
    return URL.create(
        "mysql+asyncmy",
        username=s.metrics_db_user,
        password=s.metrics_db_password,
        host=s.metrics_db_host,
        port=s.metrics_db_port,
        database=s.metrics_db_name,
        query={"charset": "utf8mb4"},
    )


def make_engine(settings: Settings | None = None) -> AsyncEngine:
    return create_async_engine(async_url(settings or get_settings()), pool_pre_ping=True)
