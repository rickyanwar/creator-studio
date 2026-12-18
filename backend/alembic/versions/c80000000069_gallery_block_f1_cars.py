"""Add gallery_block_f1_cars toggle to settings."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000069"
down_revision = "c80000000068"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '10s'")

    op.add_column(
        "settings",
        sa.Column("gallery_block_f1_cars", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade():
    op.drop_column("settings", "gallery_block_f1_cars")
