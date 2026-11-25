"""PostgreSQL connection pool and migrations."""

from __future__ import annotations

from contextlib import contextmanager
from importlib import resources  # nosemgrep  (requires Python >= 3.11, see pyproject.toml)

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


class Database:
    def __init__(self, url: str, min_size: int = 1, max_size: int = 10):
        self.url = url
        self.pool = ConnectionPool(url, min_size=min_size, max_size=max_size, kwargs={"row_factory": dict_row}, open=True)

    @contextmanager
    def tx(self):
        """Yield a cursor inside a transaction (commit on success, rollback on error)."""
        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    yield cur

    def migrate(self) -> None:
        files = sorted(
            (f for f in resources.files("agentcore_cn_memory.migrations").iterdir() if f.name.endswith(".sql")),
            key=lambda f: f.name,
        )
        with self.tx() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(727274)")  # serialize concurrent migrators
            cur.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
            cur.execute("SELECT version FROM schema_migrations")
            applied = {row["version"] for row in cur.fetchall()}
            for f in files:
                if f.name not in applied:
                    cur.execute(f.read_text())
                    cur.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (f.name,))

    def close(self) -> None:
        self.pool.close()
