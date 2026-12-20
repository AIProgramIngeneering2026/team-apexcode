"""PostgreSQL-specific transaction/race regression tests."""

import os

import pytest

from tests.storage.helpers import new_notification, run_together

pytestmark = pytest.mark.postgres


def test_concurrent_idempotent_create_rolls_back_before_read(tmp_path):
    if not os.environ.get("NOTIFY_TEST_POSTGRES_URL"):
        pytest.skip("NOTIFY_TEST_POSTGRES_URL is not configured")
    pytest.importorskip("psycopg")
    from tests.storage.impl_postgres import make

    repo = make(tmp_path)
    results = run_together(
        2,
        lambda _index: repo.create(new_notification(), "same-key", "same-hash"),
    )
    assert sum(result.created for result in results) == 1
    assert results[0].notification.id == results[1].notification.id
    repo._engine.dispose()
