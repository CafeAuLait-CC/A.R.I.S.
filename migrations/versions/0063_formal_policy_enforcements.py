"""Keep explicit formal policy selections separate from shadow publications."""

import sqlalchemy as sa
from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "policy_enforcements",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("namespace", sa.String(128), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("source_id", sa.String(36), sa.ForeignKey("policy_versions.id")),
        sa.Column("source_version", sa.Integer()),
        sa.Column("source_fingerprint", sa.String(64)),
        sa.Column("shadow_publication_id", sa.String(36), sa.ForeignKey("policy_publications.id")),
        sa.Column("previous_id", sa.String(36), sa.ForeignKey("policy_enforcements.id")),
        sa.Column("published_by", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("command_id", sa.String(36), sa.ForeignKey("commands.id"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("runtime_fingerprint", sa.String(64), nullable=False),
        sa.Column("requirements_fingerprint", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_enforcement", sa.Text(), nullable=False),
        sa.UniqueConstraint("namespace", "name", "revision", name="uq_policy_enforcement_revision"),
        sa.UniqueConstraint("command_id", name="uq_policy_enforcement_command"),
        sa.CheckConstraint(
            "revision>0 AND ((revision=1 AND previous_id IS NULL) OR "
            "(revision>1 AND previous_id IS NOT NULL))",
            name="ck_policy_enforcement_revision",
        ),
        sa.CheckConstraint(
            "((enabled=true AND source_id IS NOT NULL AND source_version IS NOT NULL "
            "AND source_version>0 "
            "AND source_fingerprint IS NOT NULL AND length(source_fingerprint)=64 "
            "AND shadow_publication_id IS NOT NULL) OR "
            "(enabled=false AND source_id IS NULL AND source_version IS NULL "
            "AND source_fingerprint IS NULL AND shadow_publication_id IS NULL))",
            name="ck_policy_enforcement_source",
        ),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(runtime_fingerprint)=64 "
            "AND length(requirements_fingerprint)=64 AND length(canonical_enforcement)>0 "
            "AND length(canonical_enforcement)<=65536",
            name="ck_policy_enforcement_size",
        ),
    )
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            "CREATE FUNCTION aris_policy_enforcement_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'policy enforcement is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        op.execute(
            "CREATE TRIGGER policy_enforcements_immutable BEFORE UPDATE OR DELETE ON "
            "policy_enforcements FOR EACH ROW EXECUTE FUNCTION aris_policy_enforcement_immutable()"
        )
        op.execute(
            "CREATE TRIGGER policy_enforcements_no_truncate BEFORE TRUNCATE ON "
            "policy_enforcements FOR EACH STATEMENT EXECUTE FUNCTION "
            "aris_policy_enforcement_immutable()"
        )
    elif dialect == "sqlite":
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER policy_enforcements_no_{operation.lower()} BEFORE {operation} "
                "ON policy_enforcements BEGIN "
                "SELECT RAISE(ABORT,'policy enforcement is immutable'); END"
            )
    else:
        raise RuntimeError("unsupported policy enforcement database")


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.select(sa.func.count()).select_from(sa.table("policy_enforcements"))
    ):
        raise RuntimeError("policy enforcement history prevents downgrade")
    op.drop_table("policy_enforcements")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_policy_enforcement_immutable()")
