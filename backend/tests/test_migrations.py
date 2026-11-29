"""Startup schema work (core/migrations.py).

Every instance runs `run_migrations()` when it starts: at each deploy, and each time
autoscaling adds one. Postgres takes a table's lock before it reads IF NOT EXISTS, and
ALTER TABLE takes ACCESS EXCLUSIVE even when it changes nothing, so a schema statement
that runs on every start blocks its table each time, and while it waits behind a long
transaction every new query on that table queues behind it. Until Nov 2026 ten index
statements and two ALTER TABLE statements on the chat table ran on every start.
"""

import re

from sqlalchemy import event, text

from app.core.database import engine
from app.core.migrations import index_exists, run_migrations

SCHEMA_STATEMENT = re.compile(r"\s*(create|alter|drop|comment|reindex|vacuum|cluster|lock)\b", re.I)


def _statements_run_by_migrations():
    seen = []

    def capture(conn, cursor, statement, params, context, executemany):
        seen.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        run_migrations()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    return seen


def test_a_start_on_an_up_to_date_database_changes_no_schema():
    run_migrations()  # up to date, whatever this database saw before
    schema_statements = [s for s in _statements_run_by_migrations() if SCHEMA_STATEMENT.match(s)]
    assert schema_statements == []


def test_a_checked_step_still_repairs_what_needs_it():
    """The checks skip only work that is done: a missing index is created again, and a
    default on conversations.updated_at (which made every message look edited) is dropped."""
    with engine.connect() as conn:
        conn.execute(text("DROP INDEX IF EXISTS idx_documents_category"))
        conn.execute(text("ALTER TABLE conversations ALTER COLUMN updated_at SET DEFAULT now()"))
        conn.commit()

    run_migrations()

    with engine.connect() as conn:
        assert index_exists(conn, "idx_documents_category")
        default = conn.execute(text(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'conversations' "
            "AND column_name = 'updated_at'"
        )).scalar()
        assert default is None
