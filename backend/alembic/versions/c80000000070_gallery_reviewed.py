"""Add reviewed_at and reviewed_by to gallery_images."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000070"
down_revision = "c80000000069"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '10s'")

    op.add_column("gallery_images", sa.Column("reviewed_at", sa.DateTime(), nullable=True))
    op.add_column("gallery_images", sa.Column("reviewed_by", sa.String(length=64), nullable=True))


def downgrade():
    op.drop_column("gallery_images", "reviewed_by")
    op.drop_column("gallery_images", "reviewed_at")
