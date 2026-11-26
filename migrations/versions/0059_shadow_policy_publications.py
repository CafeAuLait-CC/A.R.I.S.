"""Append shadow policy selections without changing reservation enforcement."""

import sqlalchemy as sa
from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "policy_publications",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("namespace", sa.String(128), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("source_id", sa.String(36), sa.ForeignKey("policy_versions.id"), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("source_fingerprint", sa.String(64), nullable=False),
        sa.Column("previous_id", sa.String(36), sa.ForeignKey("policy_publications.id")),
        sa.Column("published_by", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("command_id", sa.String(36), sa.ForeignKey("commands.id"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_publication", sa.Text(), nullable=False),
        sa.UniqueConstraint("namespace", "name", "revision", name="uq_policy_publication_revision"),
        sa.UniqueConstraint("command_id", name="uq_policy_publication_command"),
        sa.CheckConstraint(
            "revision>0 AND source_version>0", name="ck_policy_publication_revision"
        ),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(source_fingerprint)=64 "
            "AND length(canonical_publication)>0 AND length(canonical_publication)<=65536",
            name="ck_policy_publication_size",
        ),
    )
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            "CREATE FUNCTION aris_policy_publication_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'policy publication is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        op.execute(
            "CREATE TRIGGER policy_publications_immutable BEFORE UPDATE OR DELETE ON "
            "policy_publications FOR EACH ROW EXECUTE FUNCTION aris_policy_publication_immutable()"
        )
        op.execute(
            "CREATE TRIGGER policy_publications_no_truncate BEFORE TRUNCATE ON "
            "policy_publications FOR EACH STATEMENT EXECUTE FUNCTION "
            "aris_policy_publication_immutable()"
        )
    elif dialect == "sqlite":
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER policy_publications_no_{operation.lower()} BEFORE {operation} "
                "ON policy_publications BEGIN "
                "SELECT RAISE(ABORT,'policy publication is immutable'); END"
            )
    else:
        raise RuntimeError("unsupported policy publication database")


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.select(sa.func.count()).select_from(sa.table("policy_publications"))
    ):
        raise RuntimeError("policy publication history prevents downgrade")
    op.drop_table("policy_publications")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_policy_publication_immutable()")
