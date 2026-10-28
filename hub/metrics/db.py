"""Connection helper. The metrics app is the only writer to this database."""
import os

import pymysql


def connect(database: str | None = None, autocommit: bool = True):
    return pymysql.connect(
        host=os.environ.get("METRICS_DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("METRICS_DB_PORT", "3306")),
        user=os.environ.get("METRICS_DB_USER", "metrics"),
        password=os.environ.get("METRICS_DB_PASSWORD", ""),
        database=database if database is not None else os.environ.get("METRICS_DB_NAME", "cypher_metrics"),
        charset="utf8mb4",
        autocommit=autocommit,
    )
