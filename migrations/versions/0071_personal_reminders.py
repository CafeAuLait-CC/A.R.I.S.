"""Owner-scoped single-use personal reminders."""

import sqlalchemy as sa
from alembic import op

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "personal_reminders",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("namespace", sa.String(128), nullable=False),
        sa.Column("owner_id", sa.String(36), nullable=False),
        sa.Column("notice_event_id", sa.String(36), nullable=False, unique=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "state IN ('scheduled','cancelled','dispatching','expired')",
            name="ck_personal_reminder_state",
        ),
        sa.CheckConstraint(
            "version>0 AND updated_at>=created_at AND due_at>created_at",
            name="ck_personal_reminder_time",
        ),
        sa.CheckConstraint(
            "length(body)>0 AND length(body)<=1000 AND length(fingerprint)=64",
            name="ck_personal_reminder_body",
        ),
    )
    op.create_index(
        "ix_personal_reminders_owner",
        "personal_reminders",
        ["namespace", "owner_id", "state", "id"],
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM personal_reminders")):
        raise RuntimeError("Retained personal reminders prevent downgrade")
    op.drop_table("personal_reminders")
