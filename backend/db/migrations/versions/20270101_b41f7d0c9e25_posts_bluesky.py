"""table posts_bluesky

Revision ID: b41f7d0c9e25
Revises: e7a1c94b2d60
Create Date: 2027-01-01 19:00:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b41f7d0c9e25"
down_revision: Union[str, None] = "e7a1c94b2d60"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "posts_bluesky",
        sa.Column("cle", sa.String(length=100), nullable=False),
        sa.Column("uri", sa.Text(), nullable=False),
        sa.Column("cid", sa.Text(), nullable=False),
        sa.Column(
            "publie_le",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("cle"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("posts_bluesky")
