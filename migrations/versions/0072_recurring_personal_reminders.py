"""Keep recurring definitions separate from their immutable reminder instances."""

import sqlalchemy as sa
from alembic import op

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "personal_reminder_series",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("namespace", sa.String(128), nullable=False),
        sa.Column("owner_id", sa.String(36), nullable=False),
        sa.Column("definition", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("current_id", sa.String(36), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("skipped", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('active','cancelled','completed')", name="ck_personal_reminder_series_state"
        ),
        sa.CheckConstraint(
            "version>0 AND ordinal>=0 AND skipped>=0 AND updated_at>=created_at",
            name="ck_personal_reminder_series_progress",
        ),
        sa.CheckConstraint(
            "length(definition)>0 AND length(definition)<=8192 AND length(fingerprint)=64",
            name="ck_personal_reminder_series_definition",
        ),
    )
    op.create_index(
        "ix_personal_reminder_series_owner",
        "personal_reminder_series",
        ["namespace", "owner_id", "state", "id"],
    )
    with op.batch_alter_table("personal_reminders") as batch:
        batch.add_column(sa.Column("series_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("series_ordinal", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_personal_reminders_series", "personal_reminder_series", ["series_id"], ["id"]
        )
        batch.create_check_constraint(
            "ck_personal_reminder_series_link",
            "(series_id IS NULL AND series_ordinal IS NULL) OR "
            "(series_id IS NOT NULL AND series_ordinal IS NOT NULL AND series_ordinal>=0)",
        )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM personal_reminder_series")) or (
        op.get_bind().scalar(sa.text("SELECT count(*) FROM personal_reminders"))
    ):
        raise RuntimeError("Retained personal reminders or recurring definitions prevent downgrade")
    with op.batch_alter_table("personal_reminders") as batch:
        batch.drop_constraint("fk_personal_reminders_series", type_="foreignkey")
        batch.drop_constraint("ck_personal_reminder_series_link", type_="check")
        batch.drop_column("series_ordinal")
        batch.drop_column("series_id")
    op.drop_table("personal_reminder_series")
