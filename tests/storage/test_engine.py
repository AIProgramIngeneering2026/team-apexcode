"""Backend engine factory tests."""

import pytest

from notify.storage.engine import create_engine_for_url


def test_sqlite_engine_uses_existing_factory(tmp_path):
    engine = create_engine_for_url(f"sqlite:///{(tmp_path / 'engine.db').as_posix()}")
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
    finally:
        engine.dispose()


def test_postgres_engine_configuration_without_connecting():
    pytest.importorskip("psycopg")
    engine = create_engine_for_url("postgresql+psycopg://user:pass@localhost:5432/notify")
    try:
        assert engine.pool._pre_ping is True
        assert engine.pool.size() == 5
        assert engine.pool._max_overflow == 5
    finally:
        engine.dispose()


def test_unknown_engine_scheme_is_rejected():
    with pytest.raises(ValueError, match="Unsupported database URL"):
        create_engine_for_url("mysql://localhost/notify")
