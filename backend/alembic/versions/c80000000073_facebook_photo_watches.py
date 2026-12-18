"""Remember Facebook photos below a source's minimum so they can be re-checked for 30 hours."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000073"
down_revision = "c80000000072"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.create_table(
        "facebook_photo_watches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "source_id", sa.Integer(), sa.ForeignKey("facebook_photo_sources.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("fbid", sa.String(64), nullable=False),
        sa.Column("image_url", sa.Text(), nullable=False),
        sa.Column("alt_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("viewer_width", sa.Integer(), nullable=True),
        sa.Column("viewer_height", sa.Integer(), nullable=True),
        sa.Column("first_checked_at", sa.DateTime(), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(), nullable=True),
        sa.Column("last_count", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("source_id", "fbid", name="uq_facebook_photo_watches_source_fbid"),
    )


def downgrade():
    op.drop_table("facebook_photo_watches")
