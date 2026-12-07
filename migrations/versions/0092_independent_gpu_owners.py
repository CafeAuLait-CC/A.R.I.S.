"""Independent user residency claims on a shared physical GPU."""

import sqlalchemy as sa
from alembic import op

revision = "0092"
down_revision = "0091"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("usage_ledger_claims") as batch:
        batch.add_column(sa.Column("owner_id", sa.String(36), nullable=True))
    op.execute(
        "UPDATE usage_ledger_claims SET owner_id=(SELECT owner_id FROM usage_ledger_entries "
        "WHERE usage_ledger_entries.id=usage_ledger_claims.entry_id)"
    )
    with op.batch_alter_table("usage_ledger_claims") as batch:
        batch.alter_column("owner_id", existing_type=sa.String(36), nullable=False)
        batch.create_foreign_key("fk_usage_claim_owner", "users", ["owner_id"], ["id"])
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint("ex_usage_ledger_gpu_interval", "usage_ledger_claims")
        op.execute(
            "ALTER TABLE usage_ledger_claims ADD CONSTRAINT ex_usage_ledger_gpu_interval "
            "EXCLUDE USING gist (gpu_uuid public.gist_text_ops WITH =, "
            "owner_id public.gist_text_ops WITH =, tstzrange(start_at,end_at,'[)') WITH &&)"
        )
        op.execute(
            "CREATE FUNCTION aris_usage_claim_owner() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN IF NOT EXISTS (SELECT 1 FROM usage_ledger_entries e WHERE e.id=NEW.entry_id "
            "AND e.kind='measurement' AND e.owner_id=NEW.owner_id AND e.node_id=NEW.node_id "
            "AND e.gpu_uuid=NEW.gpu_uuid AND e.start_at=NEW.start_at AND e.end_at=NEW.end_at) "
            "THEN RAISE EXCEPTION 'usage claim differs from its immutable measurement' "
            "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            "CREATE TRIGGER usage_claim_owner_matches BEFORE INSERT OR UPDATE ON "
            "usage_ledger_claims FOR EACH ROW EXECUTE FUNCTION aris_usage_claim_owner()"
        )
    else:
        for action in ("INSERT", "UPDATE"):
            op.execute(
                f"CREATE TRIGGER usage_claim_owner_{action.lower()} BEFORE {action} ON "
                "usage_ledger_claims WHEN NOT EXISTS (SELECT 1 FROM usage_ledger_entries e "
                "WHERE e.id=NEW.entry_id AND e.kind='measurement' AND e.owner_id=NEW.owner_id "
                "AND e.node_id=NEW.node_id AND e.gpu_uuid=NEW.gpu_uuid AND e.start_at=NEW.start_at "
                "AND e.end_at=NEW.end_at) BEGIN SELECT RAISE(ABORT,'usage claim differs from "
                "its immutable measurement'); END"
            )


def downgrade() -> None:
    # PostgreSQL refuses this downgrade if legitimate concurrent users now overlap.
    # It must never discard such measurements merely to recover the old constraint.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER usage_claim_owner_matches ON usage_ledger_claims")
        op.execute("DROP FUNCTION aris_usage_claim_owner()")
        op.drop_constraint("ex_usage_ledger_gpu_interval", "usage_ledger_claims")
        op.execute(
            "ALTER TABLE usage_ledger_claims ADD CONSTRAINT ex_usage_ledger_gpu_interval "
            "EXCLUDE USING gist (gpu_uuid public.gist_text_ops WITH =, "
            "tstzrange(start_at,end_at,'[)') WITH &&)"
        )
    else:
        for action in ("insert", "update"):
            op.execute(f"DROP TRIGGER usage_claim_owner_{action}")
    with op.batch_alter_table("usage_ledger_claims") as batch:
        batch.drop_constraint("fk_usage_claim_owner", type_="foreignkey")
        batch.drop_column("owner_id")
