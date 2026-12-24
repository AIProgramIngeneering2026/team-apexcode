"""Copy an existing Notify SQLite database into a migrated PostgreSQL database."""

import argparse
from datetime import datetime
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

ROOT = Path(__file__).resolve().parents[1]
# родитель раньше потомка: на таблицы советов (практика 8) ссылаются внешние ключи
TABLES = ("notifications", "delivery_attempts", "advice_proposals", "advice_decisions")
REQUIRED_TABLES = TABLES[:2]  # в БД до практики 8 таблиц советов ещё нет: переносим, если есть


def upgrade_postgres(url: str) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(config, "head")


def migrate(sqlite_url: str, postgres_url: str) -> dict[str, int]:
    upgrade_postgres(postgres_url)
    source = create_engine(sqlite_url)
    target = create_engine(postgres_url, pool_pre_ping=True, connect_args={"connect_timeout": 3})
    try:
        source_inspector = inspect(source)
        target_inspector = inspect(target)
        source_tables = set(source_inspector.get_table_names())
        if any(table not in source_tables for table in REQUIRED_TABLES):
            raise RuntimeError("Source database is missing Notify tables")
        copied = [table for table in TABLES if table in source_tables]
        with source.connect() as source_conn:
            expected = {
                table: source_conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
                for table in copied
            }
        with target.begin() as conn:
            for table in TABLES:
                current = conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
                if current:
                    raise RuntimeError("Target database must be empty before migration")
            for table in copied:
                source_columns = {column["name"] for column in source_inspector.get_columns(table)}
                target_columns = {column["name"] for column in target_inspector.get_columns(table)}
                columns = sorted(source_columns & target_columns)
                names = ", ".join(f'"{name}"' for name in columns)
                with source.connect() as source_conn:
                    rows = source_conn.execute(
                        text(f'SELECT {names} FROM "{table}"')
                    ).mappings()
                    batch = [dict(row) for row in rows]
                for row in batch:
                    for column in ("created_at", "updated_at", "started_at", "decided_at"):
                        if column in row and isinstance(row[column], str):
                            row[column] = datetime.fromisoformat(row[column])
                    if "ok" in row:
                        row["ok"] = bool(row["ok"])
                if batch:
                    placeholders = ", ".join(f":{name}" for name in columns)
                    conn.execute(
                        text(f'INSERT INTO "{table}" ({names}) VALUES ({placeholders})'), batch
                    )
            conn.execute(
                text(
                    "SELECT setval(pg_get_serial_sequence('delivery_attempts', 'id'), "
                    "COALESCE((SELECT MAX(id) FROM delivery_attempts), 1), "
                    "EXISTS (SELECT 1 FROM delivery_attempts))"
                )
            )
        actual = {}
        with target.connect() as conn:
            for table in copied:
                actual[table] = conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
        if actual != expected:
            raise RuntimeError(f"Row count mismatch: expected {expected}, got {actual}")
        return actual
    finally:
        source.dispose()
        target.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite-url", required=True)
    parser.add_argument("--postgres-url", required=True)
    args = parser.parse_args()
    result = migrate(args.sqlite_url, args.postgres_url)
    print("Migration completed; row counts:", result)


if __name__ == "__main__":
    main()
