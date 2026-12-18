"""Add per-brand Pinterest switches: AI photo restore, long article, ChatGPT identification."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000072"
down_revision = "c80000000071"
branch_labels = None
depends_on = None

COLUMNS = ("pinterest_ai_restore", "pinterest_long_article", "pinterest_chatgpt_identify")


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    for name in COLUMNS:
        op.add_column("target_fanpages", sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    for name in reversed(COLUMNS):
        op.drop_column("target_fanpages", name)
