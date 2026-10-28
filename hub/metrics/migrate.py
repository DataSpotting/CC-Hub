"""Apply numbered SQL migrations in migrations/ in order.

Changes are additive: a migration is never edited once applied, a new file is
added instead. Each file holds plain statements separated by a semicolon at the
end of a line (no stored routines), and the applied versions are recorded in
schema_migrations.
"""
import re
import sys
from pathlib import Path

from .db import connect

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


def split_statements(sql: str) -> list[str]:
    lines = [ln for ln in sql.splitlines() if not ln.lstrip().startswith("--")]
    parts = re.split(r";[ \t]*\n", "\n".join(lines) + "\n")
    return [p.strip() for p in parts if p.strip()]


def pending(applied: set[str]) -> list[Path]:
    files = sorted(p for p in MIGRATIONS_DIR.glob("*.sql") if _NAME.match(p.name))
    return [p for p in files if p.stem not in applied]


def migrate(conn) -> list[str]:
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version VARCHAR(100) NOT NULL PRIMARY KEY,"
        " applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    cur.execute("SELECT version FROM schema_migrations")
    applied = {row[0] for row in cur.fetchall()}
    done = []
    for path in pending(applied):
        for stmt in split_statements(path.read_text()):
            cur.execute(stmt)
        cur.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (path.stem,))
        done.append(path.stem)
    return done


def main() -> int:
    conn = connect()
    done = migrate(conn)
    print("applied: " + ", ".join(done) if done else "up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
