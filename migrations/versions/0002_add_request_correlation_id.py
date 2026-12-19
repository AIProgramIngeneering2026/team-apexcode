"""add notifications.request_correlation_id

ID запроса создания (`X-Correlation-ID`): по нему события фоновой обработки связываются
с запросом, который создал Job (практика 7, п. 7.2). У старых записей остаётся NULL.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("notifications") as batch:
        batch.add_column(sa.Column("request_correlation_id", sa.String(128), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("notifications") as batch:
        batch.drop_column("request_correlation_id")
