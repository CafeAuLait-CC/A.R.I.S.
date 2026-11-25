"""Retain completed results while allowing exact working proofs to expire."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None
TABLE = "usage_completed_build_seals"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "plan_id",
            sa.String(36),
            sa.ForeignKey("usage_coverage_build_plans.id"),
            primary_key=True,
        ),
        sa.Column(
            "snapshot_id",
            sa.String(36),
            sa.ForeignKey("usage_window_snapshots.id"),
            unique=True,
            nullable=False,
        ),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column("plan_fingerprint", sa.String(64), nullable=False),
        sa.Column("snapshot_fingerprint", sa.String(64), nullable=False),
        sa.Column("first_revision", sa.BigInteger(), nullable=False),
        sa.Column("through_revision", sa.BigInteger(), nullable=False),
        sa.Column("last_step_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sealed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("packed_proofs", sa.LargeBinary(327680), nullable=False),
        sa.Column("manifest_ids", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.CheckConstraint(
            "first_revision>0 AND through_revision>=first_revision AND "
            "through_revision-first_revision<4096 AND "
            "length(packed_proofs)=(through_revision-first_revision+1)*80",
            name="ck_completed_build_seal_range",
        ),
        sa.CheckConstraint(
            "length(plan_fingerprint)=64 AND length(snapshot_fingerprint)=64 "
            "AND length(fingerprint)=64 AND sealed_at>=last_step_at",
            name="ck_completed_build_seal_fingerprints",
        ),
    )
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.create_index(
            "ix_completed_build_seal_manifests",
            TABLE,
            ["manifest_ids"],
            postgresql_using="gin",
            postgresql_ops={"manifest_ids": "jsonb_path_ops"},
            postgresql_with={"fastupdate": "off"},
        )
        op.execute(
            "CREATE FUNCTION aris_completed_build_seal_immutable() RETURNS trigger LANGUAGE "
            "plpgsql AS $$ BEGIN RAISE EXCEPTION 'completed build seals are immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for action, level in (("UPDATE OR DELETE", "ROW"), ("TRUNCATE", "STATEMENT")):
            suffix = "immutable" if level == "ROW" else "no_truncate"
            op.execute(
                f"CREATE TRIGGER completed_build_seal_{suffix} BEFORE {action} ON {TABLE} "
                f"FOR EACH {level} EXECUTE FUNCTION aris_completed_build_seal_immutable()"
            )
    elif dialect == "sqlite":
        for action in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER completed_build_seal_{action.lower()} BEFORE {action} "
                f"ON {TABLE} BEGIN SELECT RAISE(ABORT,"
                "'completed build seals are immutable'); END"
            )
    protect_proofs(retirement=True)


def protect_proofs(*, retirement: bool) -> None:
    dialect = op.get_bind().dialect.name
    binding = (
        "JOIN usage_coverage_build_plans p ON p.id=s.plan_id "
        "AND p.fingerprint=s.plan_fingerprint AND p.node_id=s.node_id "
        "JOIN usage_window_snapshots w ON w.id=s.snapshot_id "
        "AND w.fingerprint=s.snapshot_fingerprint AND w.node_id=s.node_id "
    )
    if dialect == "postgresql":
        step = (
            "IF TG_OP='DELETE' AND TG_TABLE_NAME='usage_coverage_build_steps' THEN IF EXISTS "
            f"(SELECT 1 FROM {TABLE} s {binding} WHERE s.plan_id=OLD.plan_id "
            "AND OLD.revision BETWEEN s.first_revision AND s.through_revision "
            "AND s.manifest_ids->>((OLD.revision-s.first_revision)::integer)=OLD.manifest_id "
            "AND substring(s.packed_proofs FROM ((OLD.revision-s.first_revision)*80+1)::integer "
            "FOR 16)=decode(replace(OLD.manifest_id,'-',''),'hex') "
            "AND substring(s.packed_proofs FROM ((OLD.revision-s.first_revision)*80+49)::integer "
            "FOR 32)=decode(OLD.canonical_step::jsonb#>>'{manifest,fingerprint}','hex') "
            "AND substring(s.packed_proofs FROM ((OLD.revision-s.first_revision)*80+17)::integer "
            "FOR 32)=decode(OLD.fingerprint,'hex')) THEN RETURN OLD; END IF; END IF; "
            if retirement
            else ""
        )
        manifest = (
            "IF TG_OP='DELETE' THEN IF EXISTS "
            f"(SELECT 1 FROM {TABLE} s {binding} "
            "JOIN LATERAL jsonb_array_elements_text(s.manifest_ids) WITH ORDINALITY "
            "AS ids(value,ordinality) ON ids.value=OLD.id "
            "WHERE s.node_id=OLD.node_id AND s.manifest_ids @> jsonb_build_array(OLD.id) AND "
            "substring(s.packed_proofs FROM ((ids.ordinality-1)*80+1)::integer FOR 16)="
            "decode(replace(OLD.id,'-',''),'hex') AND "
            "substring(s.packed_proofs FROM ((ids.ordinality-1)*80+49)::integer FOR 32)="
            "decode(OLD.fingerprint,'hex')) THEN RETURN OLD; END IF; END IF; "
            if retirement
            else ""
        )
        for name, allowed, message in (
            ("aris_coverage_build_immutable", step, "coverage build history is immutable"),
            ("aris_coverage_immutable", manifest, "processing coverage history is immutable"),
        ):
            op.execute(
                f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN " + allowed + f"RAISE EXCEPTION '{message}' "
                "USING ERRCODE='23000'; END $$"
            )
    elif dialect == "sqlite":
        for table, trigger, match, message in (
            (
                "usage_coverage_build_steps",
                "usage_coverage_build_steps_delete",
                "s.plan_id=OLD.plan_id AND OLD.revision BETWEEN s.first_revision "
                "AND s.through_revision AND "
                "json_extract(s.manifest_ids,'$['||(OLD.revision-s.first_revision)||']')="
                "OLD.manifest_id AND lower(hex(substr(s.packed_proofs,"
                "(OLD.revision-s.first_revision)*80+1,16)))=replace(OLD.manifest_id,'-','') "
                "AND lower(hex(substr(s.packed_proofs,(OLD.revision-s.first_revision)*80+49,32)))="
                "json_extract(OLD.canonical_step,'$.manifest.fingerprint') "
                "AND lower(hex(substr(s.packed_proofs,"
                "(OLD.revision-s.first_revision)*80+17,32)))=OLD.fingerprint",
                "coverage build history is immutable",
            ),
            (
                "usage_coverage_manifests",
                "coverage_no_delete",
                "s.node_id=OLD.node_id AND EXISTS (SELECT 1 FROM json_each(s.manifest_ids) ids "
                "WHERE ids.value=OLD.id "
                "AND lower(hex(substr(s.packed_proofs,ids.key*80+1,16)))="
                "replace(OLD.id,'-','') AND lower(hex(substr(s.packed_proofs,ids.key*80+49,32)))="
                "OLD.fingerprint)",
                "processing coverage history is immutable",
            ),
        ):
            op.execute(f"DROP TRIGGER {trigger}")
            allowed = (
                f"WHEN NOT EXISTS (SELECT 1 FROM {TABLE} s {binding} WHERE {match}) "
                if retirement
                else ""
            )
            op.execute(
                f"CREATE TRIGGER {trigger} BEFORE DELETE ON {table} "
                + allowed
                + f"BEGIN SELECT RAISE(ABORT,'{message}'); END"
            )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError("Cannot discard completed build proof seals")
    protect_proofs(retirement=False)
    op.drop_table(TABLE)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_completed_build_seal_immutable()")
