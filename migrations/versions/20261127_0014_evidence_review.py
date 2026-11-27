"""Evidence review: news items wait for a coordinator's Accept/Reject (PRD §3.9).

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-27

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("news_items") as t:
        t.drop_constraint(op.f("ck_news_items_state"), type_="check")
        t.create_check_constraint("state", "state IN ('pending', 'accepted', 'rejected')")
        t.add_column(sa.Column("decided_by", sa.Uuid(), nullable=True))
        t.add_column(sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True))
        t.add_column(sa.Column("decision_note", sa.Text(), nullable=True))
        t.create_foreign_key(
            op.f("fk_news_items_decided_by_users"), "users", ["decided_by"], ["user_id"]
        )
    op.create_index("ix_news_items_state", "news_items", ["state"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_news_items_state", table_name="news_items")
    op.execute("UPDATE news_items SET state = 'rejected' WHERE state = 'pending'")
    with op.batch_alter_table("news_items") as t:
        t.drop_constraint(op.f("fk_news_items_decided_by_users"), type_="foreignkey")
        t.drop_column("decision_note")
        t.drop_column("decided_at")
        t.drop_column("decided_by")
        t.drop_constraint(op.f("ck_news_items_state"), type_="check")
        t.create_check_constraint("state", "state IN ('accepted', 'rejected')")
