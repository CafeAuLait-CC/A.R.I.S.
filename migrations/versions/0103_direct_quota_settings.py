"""Append exact administrator-confirmed quota settings without rewriting legacy reviews."""

import sqlalchemy as sa
from alembic import op

revision = "0103"
down_revision = "0102"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "quota_policy_settings",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("namespace", sa.String(128), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("source_id", sa.String(36), sa.ForeignKey("policy_versions.id"), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("source_fingerprint", sa.String(64), nullable=False),
        sa.Column("previous_id", sa.String(36), nullable=False),
        sa.Column("previous_settings_id", sa.String(36), sa.ForeignKey("quota_policy_settings.id")),
        sa.Column(
            "legacy_anchor_id",
            sa.String(36),
            sa.ForeignKey("policy_enforcements.id"),
            nullable=False,
        ),
        sa.Column("published_by", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("command_id", sa.String(36), sa.ForeignKey("commands.id"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("runtime_fingerprint", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_settings", sa.Text(), nullable=False),
        sa.UniqueConstraint("namespace", "name", "revision", name="uq_quota_settings_revision"),
        sa.UniqueConstraint("command_id", name="uq_quota_settings_command"),
        sa.CheckConstraint("revision>1 AND source_version>0", name="ck_quota_settings_revision"),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(runtime_fingerprint)=64 "
            "AND length(source_fingerprint)=64 AND length(canonical_settings)>0 "
            "AND length(canonical_settings)<=65536",
            name="ck_quota_settings_body",
        ),
        sa.CheckConstraint(
            "(previous_settings_id IS NULL AND previous_id=legacy_anchor_id) OR "
            "(previous_settings_id IS NOT NULL AND previous_id=previous_settings_id)",
            name="ck_quota_settings_predecessor",
        ),
    )
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        for operation in ("UPDATE OR DELETE", "TRUNCATE"):
            suffix = "immutable" if operation != "TRUNCATE" else "no_truncate"
            level = "ROW" if operation != "TRUNCATE" else "STATEMENT"
            op.execute(
                f"CREATE TRIGGER quota_policy_settings_{suffix} BEFORE {operation} "
                "ON quota_policy_settings FOR EACH "
                + level
                + " EXECUTE FUNCTION aris_policy_enforcement_immutable()"
            )
    elif dialect == "sqlite":
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER quota_policy_settings_no_{operation.lower()} BEFORE {operation} "
                "ON quota_policy_settings BEGIN "
                "SELECT RAISE(ABORT,'quota settings are immutable'); END"
            )
    else:
        raise RuntimeError("Unsupported quota settings database")


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.select(sa.func.count()).select_from(sa.table("quota_policy_settings"))
    ):
        raise RuntimeError("Confirmed quota settings prevent downgrade")
    op.drop_table("quota_policy_settings")
