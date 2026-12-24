"""add advice_proposals and advice_decisions

Предложения агента и решения оператора (практика 8, ADR-0008). Таблицы `notifications` и
`delivery_attempts` не меняются: старые записи и старые клиенты работают как прежде.
Имена ограничений заданы явно, чтобы downgrade работал одинаково на SQLite и PostgreSQL.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "advice_proposals",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("notification_id", sa.String(36), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_correlation_id", sa.String(128), nullable=True),
        sa.ForeignKeyConstraint(
            ["notification_id"], ["notifications.id"], name="fk_advice_notification"
        ),
        # одно предложение на завершённую попытку (она же уведомление, ADR-0008)
        sa.UniqueConstraint("notification_id", name="uq_advice_notification"),
        sa.CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_advice_confidence"),
    )
    op.create_table(
        "advice_decisions",
        sa.Column("advice_id", sa.String(36), primary_key=True),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decision_correlation_id", sa.String(128), nullable=True),
        # первое решение окончательно: PRIMARY KEY не пускает второе
        sa.ForeignKeyConstraint(["advice_id"], ["advice_proposals.id"], name="fk_decisions_advice"),
        sa.CheckConstraint("decision IN ('accepted', 'rejected')", name="ck_decisions_decision"),
    )


def downgrade() -> None:
    op.drop_table("advice_decisions")
    op.drop_table("advice_proposals")
