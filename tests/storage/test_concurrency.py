"""Гонки: ровно одна из конкурирующих операций применяется.

Реальные потоки на общем файле SQLite; `Barrier` запускает операции одновременно.
"""

from notify.domain.errors import InvalidTransition
from notify.domain.notification import NotificationStatus as S
from tests.storage.helpers import make_sql_repo, new_notification, run_together, to_state


def test_cancel_and_claim_race_applies_exactly_one(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    for round_number in range(30):
        notification_id = to_state(repo, "accepted", key=f"key-{round_number}")

        def operation(index: int, notification_id=notification_id):
            if index == 0:
                try:
                    repo.cancel(notification_id)
                except InvalidTransition:
                    return "cancel-lost"
                return "cancel-won"
            return "claim-won" if repo.claim(notification_id) is not None else "claim-lost"

        outcomes = run_together(2, operation)
        assert sorted(outcomes) in (
            ["cancel-lost", "claim-won"],
            ["cancel-won", "claim-lost"],
        ), outcomes
        expected = S.CANCELLED if "cancel-won" in outcomes else S.SENDING
        assert repo.get(notification_id).status is expected


def test_parallel_create_with_same_key_creates_one_record(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    results = run_together(16, lambda _: repo.create(new_notification(), "same-key", "hash"))
    assert sum(1 for result in results if result.created) == 1
    assert len({result.notification.id for result in results}) == 1
    assert repo.list(None, 50, 0)[1] == 1


def test_parallel_claim_returns_notification_to_exactly_one_worker(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "accepted")
    results = run_together(8, lambda _: repo.claim(notification_id))
    assert sum(1 for result in results if result is not None) == 1
    assert repo.get(notification_id).status is S.SENDING


def test_parallel_writes_do_not_fail_with_database_is_locked(tmp_path):
    _url, repo = make_sql_repo(tmp_path)

    def operation(index: int):
        for number in range(10):
            repo.create(new_notification(), f"key-{index}-{number}", "hash")

    run_together(8, operation)  # исключение в любом потоке уронит тест
    assert repo.list(None, 200, 0)[1] == 80
