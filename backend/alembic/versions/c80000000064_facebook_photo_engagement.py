"""Add Mode 6 source minimum_likes and idea source engagement columns."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000064"
down_revision = "c80000000062"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.add_column("facebook_photo_sources", sa.Column("minimum_likes", sa.Integer(), nullable=True))
    op.add_column("facebook_photo_ideas", sa.Column("source_post_url", sa.Text(), nullable=True))
    op.add_column("facebook_photo_ideas", sa.Column("source_likes", sa.Integer(), nullable=True))
    op.add_column("facebook_photo_ideas", sa.Column("source_comments", sa.Integer(), nullable=True))
    op.add_column("facebook_photo_ideas", sa.Column("source_reactions", sa.Integer(), nullable=True))


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.drop_column("facebook_photo_ideas", "source_reactions")
    op.drop_column("facebook_photo_ideas", "source_comments")
    op.drop_column("facebook_photo_ideas", "source_likes")
    op.drop_column("facebook_photo_ideas", "source_post_url")
    op.drop_column("facebook_photo_sources", "minimum_likes")
