import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from aris.core.commands.budgets import owned_transaction_budget, transaction_budget
from aris.core.db import build_engine, session_factory


def test_nested_reader_keeps_the_owner_ceiling_and_its_own_statement_limit(settings):
    engine = build_engine(settings.database_url)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        pytest.skip("PostgreSQL real transaction and statement timers")
    sessions = session_factory(engine)
    try:
        with sessions() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            with owned_transaction_budget(db, 100, 1000, 5000):
                db.execute(text("SELECT pg_sleep(0.12)"))
                transaction_budget(db, 20, 30, 30)
                assert db.scalar(text("SHOW transaction_timeout")) == "5s"
                assert db.scalar(text("SHOW statement_timeout")) == "30ms"
                assert db.scalar(text("SELECT 1")) == 1
                with pytest.raises(DBAPIError) as stopped:
                    db.execute(text("SELECT pg_sleep(0.12)"))
                assert stopped.value.orig.sqlstate == "57014"
            db.rollback()
            db.execute(text("SELECT 1"))
            transaction_budget(db, 20, 40, 1000)
            assert db.scalar(text("SHOW transaction_timeout")) == "1s"
    finally:
        engine.dispose()
