"""Add IG source minimum_likes and post like-tracking columns."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000066"
down_revision = "c80000000065"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.add_column("fanpage_sources", sa.Column("minimum_likes", sa.Integer(), nullable=True))
    op.add_column("posts", sa.Column("latest_like_count", sa.Integer(), nullable=True))
    op.add_column("posts", sa.Column("likes_checked_at", sa.DateTime(), nullable=True))


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.drop_column("posts", "likes_checked_at")
    op.drop_column("posts", "latest_like_count")
    op.drop_column("fanpage_sources", "minimum_likes")
