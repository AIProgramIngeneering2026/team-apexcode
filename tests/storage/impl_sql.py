"""Подключение SQL-реализации к контрактным тестам (фикстура `repo`, см. conftest.py)."""

from tests.storage.helpers import make_sql_repo

NAME = "sql"


def make(tmp_path):
    """Новая БД в файле на каждый тест: схема создаётся миграциями, не кодом приложения."""
    _url, repo = make_sql_repo(tmp_path)
    return repo
