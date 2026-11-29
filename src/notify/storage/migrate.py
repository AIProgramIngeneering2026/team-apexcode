"""Применение миграций из кода (тесты, запуск сервиса). Основной способ — `alembic upgrade head`."""

from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[3]  # корень репозитория: рядом alembic.ini и migrations/


def make_config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))  # ConfigParser: % → %%
    return config


def upgrade(url: str, revision: str = "head") -> None:
    command.upgrade(make_config(url), revision)


def downgrade(url: str, revision: str = "base") -> None:
    command.downgrade(make_config(url), revision)
