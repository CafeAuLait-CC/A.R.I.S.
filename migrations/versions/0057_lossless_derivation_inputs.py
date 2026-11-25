"""Retain one exact derivation request inside its unchanged result document."""

import sqlalchemy as sa
from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None
TABLE = "usage_derivations"
CHECK = (
    "input_in_result IN (false,true) AND ((input_in_result AND "
    "canonical_request='null') OR (NOT input_in_result AND canonical_request<>'null'))"
)
FIXED = (
    "id",
    "event_id",
    "agent_id",
    "node_id",
    "source_count",
    "identity_revision",
    "as_of",
    "created_at",
    "request_fingerprint",
    "result_fingerprint",
    "canonical_result",
)


def immutable(*, compact: bool) -> None:
    if op.get_bind().dialect.name == "postgresql":
        allowed = ""
        if compact:
            new = ",".join("NEW." + field for field in FIXED)
            old = ",".join("OLD." + field for field in FIXED)
            allowed = (
                "IF TG_OP='UPDATE' THEN IF ROW("
                + new
                + ") IS NOT DISTINCT FROM ROW("
                + old
                + ") THEN IF (NOT OLD.input_in_result AND NEW.input_in_result "
                "AND NEW.canonical_request='null') OR (OLD.input_in_result "
                "AND NOT NEW.input_in_result AND NEW.canonical_request="
                "json_extract_path_text(OLD.canonical_result::json,'request')) "
                "THEN RETURN NEW; END IF; END IF; END IF; "
            )
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_usage_derivation_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN "
            + allowed
            + "RAISE EXCEPTION 'usage derivation is immutable' USING ERRCODE='23000'; END $$"
        )
    elif op.get_bind().dialect.name == "sqlite":
        op.execute("DROP TRIGGER usage_derivation_no_update")
        condition = ""
        if compact:
            same = " AND ".join("NEW." + field + " IS OLD." + field for field in FIXED)
            condition = (
                "WHEN NOT ((" + same + ") AND ((OLD.input_in_result=0 AND "
                "NEW.input_in_result=1 AND NEW.canonical_request='null') OR "
                "(OLD.input_in_result=1 AND NEW.input_in_result=0 AND "
                "NEW.canonical_request=json_extract(OLD.canonical_result,'$.request')))) "
            )
        op.execute(
            "CREATE TRIGGER usage_derivation_no_update BEFORE UPDATE ON "
            + TABLE
            + " "
            + condition
            + "BEGIN SELECT RAISE(ABORT,'usage derivation is immutable'); END"
        )
    else:
        raise RuntimeError("Unsupported derivation input storage database")


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        # Adding a constrained column avoids copying existing derivations and their FKs.
        op.execute(
            "ALTER TABLE " + TABLE + " ADD COLUMN input_in_result BOOLEAN NOT NULL "
            "DEFAULT false CONSTRAINT ck_usage_derivation_input_storage CHECK (" + CHECK + ")"
        )
    else:
        op.add_column(
            TABLE,
            sa.Column(
                "input_in_result", sa.Boolean(), nullable=False, server_default=sa.text("false")
            ),
        )
        op.create_check_constraint("ck_usage_derivation_input_storage", TABLE, CHECK)
    immutable(compact=True)


def downgrade() -> None:
    request = (
        "json_extract_path_text(canonical_result::json,'request')"
        if op.get_bind().dialect.name == "postgresql"
        else "json_extract(canonical_result,'$.request')"
    )
    # Materialize the byte-identical copy before restoring the older layout.
    # The active trigger still requires the request to match its retained result.
    op.execute(
        "UPDATE "
        + TABLE
        + " SET canonical_request="
        + request
        + ",input_in_result=false WHERE input_in_result"
    )
    immutable(compact=False)
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint("ck_usage_derivation_input_storage", TABLE, type_="check")
    op.drop_column(TABLE, "input_in_result")
