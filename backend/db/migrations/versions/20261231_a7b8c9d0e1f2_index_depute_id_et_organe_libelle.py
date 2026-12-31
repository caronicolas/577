"""index sur depute_id (votes, amendements) et organe_libelle à 500 caractères

Revision ID: a7b8c9d0e1f2
Revises: b2c3d4e5f6a7
Create Date: 2026-12-31 23:00:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, None] = "b2c3d4e5f6a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        op.f("ix_votes_deputes_depute_id"),
        "votes_deputes",
        ["depute_id"],
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_amendements_depute_id"),
        "amendements",
        ["depute_id"],
        if_not_exists=True,
    )
    # organes.libelle accepte 500 caractères : la copie doit pouvoir les contenir
    op.alter_column(
        "reunions_commission",
        "organe_libelle",
        existing_type=sa.String(length=300),
        type_=sa.String(length=500),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "reunions_commission",
        "organe_libelle",
        existing_type=sa.String(length=500),
        type_=sa.String(length=300),
        existing_nullable=True,
        postgresql_using="left(organe_libelle, 300)",
    )
    op.drop_index(
        op.f("ix_amendements_depute_id"), table_name="amendements", if_exists=True
    )
    op.drop_index(
        op.f("ix_votes_deputes_depute_id"), table_name="votes_deputes", if_exists=True
    )
