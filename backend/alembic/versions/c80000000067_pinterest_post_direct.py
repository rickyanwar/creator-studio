"""Add a per-brand switch to post Pinterest photos without a template."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000067"
down_revision = "c80000000066"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.add_column(
        "target_fanpages",
        sa.Column("pinterest_post_direct", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.drop_column("target_fanpages", "pinterest_post_direct")
