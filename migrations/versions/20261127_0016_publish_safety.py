"""Publishing safety (security review 2026-11-27): a ``sending`` reservation so an update can
never go live twice, and superseded (not revoked) API keys so updates published with an
older key can still be checked and unpublished.

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-27

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "remote_state IN ('pending_review', 'published', 'rejected', 'withdrawn')"
NEW = "remote_state IN ('pending_review', 'sending', 'published', 'rejected', 'withdrawn')"


def upgrade() -> None:
    with op.batch_alter_table("pt_submissions") as t:
        t.drop_constraint(op.f("ck_pt_submissions_remote_state"), type_="check")
        t.create_check_constraint(op.f("ck_pt_submissions_remote_state"), NEW)
    with op.batch_alter_table("pt_tokens") as t:
        t.add_column(sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pt_tokens") as t:
        t.drop_column("superseded_at")
    op.execute("DELETE FROM pt_submissions WHERE remote_state = 'sending'")
    with op.batch_alter_table("pt_submissions") as t:
        t.drop_constraint(op.f("ck_pt_submissions_remote_state"), type_="check")
        t.create_check_constraint(op.f("ck_pt_submissions_remote_state"), OLD)
