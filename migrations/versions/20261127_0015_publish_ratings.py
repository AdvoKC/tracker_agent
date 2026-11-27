"""Publishing may re-rate (PRD §8d amendment 2026-11-27): token scopes and account email, the
rating move a published update made, and editor edits seen on Promise Tracker.

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-27

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("pt_tokens") as t:
        t.add_column(
            sa.Column(
                "scopes",
                sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
                nullable=False,
                server_default="[]",
            )
        )
        t.add_column(sa.Column("holder_email", sa.String(320), nullable=True))
    with op.batch_alter_table("pt_submissions") as t:
        t.add_column(sa.Column("rating_from", sa.String(32), nullable=True))
        t.add_column(sa.Column("rating_to", sa.String(32), nullable=True))
        t.add_column(sa.Column("remote_edited_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pt_submissions") as t:
        t.drop_column("remote_edited_at")
        t.drop_column("rating_to")
        t.drop_column("rating_from")
    with op.batch_alter_table("pt_tokens") as t:
        t.drop_column("holder_email")
        t.drop_column("scopes")
