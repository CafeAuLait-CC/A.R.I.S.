"""Persistent bounded correction work and immutable report selections."""

import sqlalchemy as sa
from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "report_correction_work",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("namespace", sa.String(length=128), nullable=False),
        sa.Column("node_id", sa.String(length=128), nullable=False),
        sa.Column("plan_id", sa.String(length=36), nullable=False),
        sa.Column("original_report_id", sa.String(length=36), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("revision_id", sa.String(length=36), nullable=False),
        sa.Column("command_id", sa.String(length=36), nullable=False),
        sa.Column("prepared_by", sa.String(length=36), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("canonical_request", sa.Text(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("stage", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_token", sa.String(length=36), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("steps", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column("verified_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("candidate_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("canonical_progress", sa.Text(), nullable=False),
        sa.CheckConstraint(
            (
                "((state IN ('ready','no_changes','failed','cancelled') AND stage='complete' "
                "AND available_at IS NULL) OR (state IN ('pending','running') AND "
                "stage<>'complete' AND available_at IS NOT NULL))"
            ),
            name="ck_report_correction_work_terminal",
        ),
        sa.CheckConstraint(
            (
                "((state='running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL"
                " AND lease_expires_at>updated_at AND available_at=lease_expires_at) OR "
                "(state<>'running' AND lease_token IS NULL AND lease_expires_at IS NULL))"
            ),
            name="ck_report_correction_work_lease",
        ),
        sa.CheckConstraint(
            "stage IN ('prepare','verify','seal','complete')",
            name="ck_report_correction_work_stage",
        ),
        sa.CheckConstraint(
            "state IN ('pending','running','ready','no_changes','failed','cancelled')",
            name="ck_report_correction_work_state",
        ),
        sa.CheckConstraint(
            (
                "state<>'ready' OR (verified_fingerprint IS NOT NULL AND "
                "length(verified_fingerprint)=64 AND candidate_fingerprint IS NOT NULL AND "
                "length(candidate_fingerprint)=64)"
            ),
            name="ck_report_correction_work_ready",
        ),
        sa.CheckConstraint(
            (
                "attempts>=0 AND consecutive_failures>=0 AND consecutive_failures<=3 AND "
                "steps>=0 AND updated_at>=created_at"
            ),
            name="ck_report_correction_work_progress",
        ),
        sa.CheckConstraint(
            (
                "length(request_fingerprint)=64 AND length(canonical_request)>0 AND "
                "length(canonical_request)<=8192 AND length(canonical_progress)<=8192"
            ),
            name="ck_report_correction_work_size",
        ),
        sa.ForeignKeyConstraint(
            ["command_id"],
            ["commands.id"],
        ),
        sa.ForeignKeyConstraint(
            ["original_report_id"],
            ["weekly_daily_coverage_results.id"],
        ),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["weekly_coverage_schedules.id"],
        ),
        sa.ForeignKeyConstraint(
            ["prepared_by"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("command_id", name="uq_report_correction_work_command"),
        sa.UniqueConstraint("revision_id"),
    )
    op.create_index(
        op.f("ix_report_correction_work_available_at"),
        "report_correction_work",
        ["available_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_report_correction_work_namespace"),
        "report_correction_work",
        ["namespace"],
        unique=False,
    )
    op.create_index(
        op.f("ix_report_correction_work_original_report_id"),
        "report_correction_work",
        ["original_report_id"],
        unique=False,
    )
    op.create_index(
        "uq_report_correction_active_day",
        "report_correction_work",
        ["original_report_id", "day"],
        unique=True,
        postgresql_where=sa.text("state IN ('pending','running')"),
        sqlite_where=sa.text("state IN ('pending','running')"),
    )
    op.create_table(
        "report_revision_publications",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("namespace", sa.String(length=128), nullable=False),
        sa.Column("plan_id", sa.String(length=36), nullable=False),
        sa.Column("original_report_id", sa.String(length=36), nullable=False),
        sa.Column("original_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("definition_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("previous_id", sa.String(length=36), nullable=True),
        sa.Column("command_id", sa.String(length=36), nullable=False),
        sa.Column("published_by", sa.String(length=36), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("week", sa.Date(), nullable=False),
        sa.Column("node_id", sa.String(length=128), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("canonical_publication", sa.Text(), nullable=False),
        sa.CheckConstraint(
            (
                "length(fingerprint)=64 AND length(original_fingerprint)=64 AND "
                "length(definition_fingerprint)=64 AND length(canonical_publication)>0 AND "
                "length(canonical_publication)<=524288"
            ),
            name="ck_report_publication_size",
        ),
        sa.CheckConstraint(
            (
                "revision>=1 AND ((revision=1 AND previous_id IS NULL) OR (revision>1 AND "
                "previous_id IS NOT NULL))"
            ),
            name="ck_report_publication_revision",
        ),
        sa.ForeignKeyConstraint(
            ["command_id"],
            ["commands.id"],
        ),
        sa.ForeignKeyConstraint(
            ["original_report_id"],
            ["weekly_daily_coverage_results.id"],
        ),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["weekly_coverage_schedules.id"],
        ),
        sa.ForeignKeyConstraint(
            ["previous_id"],
            ["report_revision_publications.id"],
        ),
        sa.ForeignKeyConstraint(
            ["published_by"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("command_id", name="uq_report_publication_command"),
        sa.UniqueConstraint(
            "original_report_id", "revision", name="uq_report_publication_revision"
        ),
    )
    dialect = op.get_bind().dialect.name
    protected = (
        "id",
        "namespace",
        "node_id",
        "plan_id",
        "original_report_id",
        "day",
        "revision_id",
        "command_id",
        "prepared_by",
        "request_fingerprint",
        "canonical_request",
        "created_at",
    )
    if dialect == "postgresql":
        op.execute(
            "CREATE FUNCTION aris_report_publication_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'report selection is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for operation, suffix, level in (
            ("UPDATE OR DELETE", "immutable", "ROW"),
            ("TRUNCATE", "no_truncate", "STATEMENT"),
        ):
            op.execute(
                f"CREATE TRIGGER report_revision_publications_{suffix} BEFORE {operation} "
                "ON report_revision_publications FOR EACH "
                + level
                + " EXECUTE FUNCTION aris_report_publication_immutable()"
            )
        changes = " OR ".join(f"NEW.{name} IS DISTINCT FROM OLD.{name}" for name in protected)
        op.execute(
            "CREATE FUNCTION aris_report_correction_inputs_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP<>'UPDATE' THEN "
            "RAISE EXCEPTION 'correction work history is retained' USING ERRCODE='23000'; "
            "END IF; IF " + changes + " THEN RAISE EXCEPTION 'correction work source is immutable' "
            "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            "CREATE TRIGGER report_correction_work_inputs_immutable BEFORE UPDATE OR DELETE "
            "ON report_correction_work FOR EACH ROW EXECUTE FUNCTION "
            "aris_report_correction_inputs_immutable()"
        )
        op.execute(
            "CREATE TRIGGER report_correction_work_no_truncate BEFORE TRUNCATE "
            "ON report_correction_work FOR EACH STATEMENT EXECUTE FUNCTION "
            "aris_report_correction_inputs_immutable()"
        )
    elif dialect == "sqlite":
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER report_revision_publications_no_{operation.lower()} "
                f"BEFORE {operation} ON report_revision_publications BEGIN "
                "SELECT RAISE(ABORT,'report selection is immutable'); END"
            )
        changes = " OR ".join(f"NEW.{name} IS NOT OLD.{name}" for name in protected)
        op.execute(
            "CREATE TRIGGER report_correction_work_inputs_immutable BEFORE UPDATE "
            "ON report_correction_work WHEN " + changes + " BEGIN "
            "SELECT RAISE(ABORT,'correction work source is immutable'); END"
        )
        op.execute(
            "CREATE TRIGGER report_correction_work_no_delete BEFORE DELETE "
            "ON report_correction_work BEGIN "
            "SELECT RAISE(ABORT,'correction work history is retained'); END"
        )
    else:
        raise RuntimeError("unsupported reporting correction database")


def downgrade() -> None:
    for name in ("report_correction_work", "report_revision_publications"):
        if op.get_bind().scalar(sa.select(sa.func.count()).select_from(sa.table(name))):
            raise RuntimeError("report correction history prevents downgrade")
    op.drop_table("report_revision_publications")
    op.drop_table("report_correction_work")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_report_publication_immutable()")
        op.execute("DROP FUNCTION aris_report_correction_inputs_immutable()")
