"""table mandats et groupe du député au moment du vote

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2027-01-01 00:00:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b8c9d0e1f2a3"
down_revision: Union[str, None] = "a7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "mandats",
        sa.Column("depute_id", sa.String(length=50), nullable=False),
        sa.Column("date_debut", sa.Date(), nullable=False),
        sa.Column("date_fin", sa.Date(), nullable=True),
        sa.ForeignKeyConstraint(["depute_id"], ["deputes.id"]),
        sa.PrimaryKeyConstraint("depute_id", "date_debut"),
        if_not_exists=True,
    )
    # Valeurs provisoires, remplacées par la prochaine ingestion des députés. Les
    # anciens députés sans date de fin sont laissés de côté : on ne sait pas encore
    # jusqu'à quand ils ont siégé.
    op.execute("""
        INSERT INTO mandats (depute_id, date_debut, date_fin)
        SELECT id, mandat_debut, mandat_fin
        FROM deputes
        WHERE mandat_debut IS NOT NULL AND (actif OR mandat_fin IS NOT NULL)
        ON CONFLICT DO NOTHING
        """)
    op.execute(
        "ALTER TABLE votes_deputes ADD COLUMN IF NOT EXISTS groupe_id VARCHAR(50)"
        " REFERENCES organes (id)"
    )


def downgrade() -> None:
    op.drop_column("votes_deputes", "groupe_id")
    op.drop_table("mandats")
