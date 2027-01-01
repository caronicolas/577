"""empreinte des scrutins, pour n'ingérer que les changements

Revision ID: e7a1c94b2d60
Revises: c0d1e2f3a4b5
Create Date: 2027-01-01 18:00:00.000000+00:00

"""

from typing import Sequence, Union

from alembic import op

revision: str = "e7a1c94b2d60"
down_revision: Union[str, None] = "c0d1e2f3a4b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE scrutins ADD COLUMN IF NOT EXISTS empreinte VARCHAR(32)")


def downgrade() -> None:
    op.drop_column("scrutins", "empreinte")
