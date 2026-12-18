"""Add card logo side and width to target_fanpages (NULL = as before: left, 20%)."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000071"
down_revision = "c80000000070"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '10s'")

    op.add_column("target_fanpages", sa.Column("card_logo_side", sa.String(5), nullable=True))
    op.add_column("target_fanpages", sa.Column("card_logo_width_pct", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("target_fanpages", "card_logo_width_pct")
    op.drop_column("target_fanpages", "card_logo_side")
