"""Подключение SQL-реализации к контрактным тестам (фикстура `repo`, см. conftest.py)."""

from notify.storage.sql import SqlAdviceRepository
from tests.storage.helpers import make_sql_repo

NAME = "sql"


def make(tmp_path):
    """Новая БД в файле на каждый тест: схема создаётся миграциями, не кодом приложения."""
    _url, repo = make_sql_repo(tmp_path)
    return repo


def make_advice(tmp_path):
    """Тот же файл БД и тот же движок для уведомлений и советов."""
    repo = make(tmp_path)
    return repo, SqlAdviceRepository(repo._engine)
