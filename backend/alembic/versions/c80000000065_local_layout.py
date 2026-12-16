"""Add settings.local_layout_enabled and target_fanpages.image_format_key."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000065"
down_revision = "c80000000064"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.add_column(
        "settings",
        sa.Column("local_layout_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "target_fanpages",
        sa.Column("image_format_key", sa.String(64), nullable=True),
    )


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.drop_column("target_fanpages", "image_format_key")
    op.drop_column("settings", "local_layout_enabled")
