"""table prises_de_parole

Revision ID: c0d1e2f3a4b5
Revises: b8c9d0e1f2a3
Create Date: 2027-01-01 01:00:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c0d1e2f3a4b5"
down_revision: Union[str, None] = "b8c9d0e1f2a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "prises_de_parole",
        sa.Column("depute_id", sa.String(length=50), nullable=False),
        sa.Column("seance_id", sa.String(length=100), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("legislature", sa.Integer(), server_default="17", nullable=False),
        sa.ForeignKeyConstraint(["depute_id"], ["deputes.id"]),
        sa.PrimaryKeyConstraint("depute_id", "seance_id"),
        if_not_exists=True,
    )
    # Colonnes ajoutées à part : la base de staging a déjà la table, créée par la PR 75
    op.execute("""
        ALTER TABLE prises_de_parole
            ADD COLUMN IF NOT EXISTS nb_interventions INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS nb_interruptions INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS a_preside BOOLEAN NOT NULL DEFAULT false
        """)
    op.execute("DROP INDEX IF EXISTS ix_prises_de_parole_depute_id")
    op.execute("DROP INDEX IF EXISTS ix_prises_de_parole_date")


def downgrade() -> None:
    op.drop_table("prises_de_parole")
