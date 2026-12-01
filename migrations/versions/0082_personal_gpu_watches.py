"""Explicit owner GPU activity watches; no subscriptions are created by migration."""

import sqlalchemy as sa
from alembic import op

revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "personal_gpu_watches",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("namespace", sa.String(128), nullable=False),
        sa.Column("owner_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("sample_agent", sa.String(128)),
        sa.Column("sample_seq", sa.BigInteger(), nullable=False),
        sa.Column("sample_at", sa.DateTime(timezone=True)),
        sa.Column("candidate_gpu", sa.String(128)),
        sa.Column("candidate_since", sa.DateTime(timezone=True)),
        sa.Column("samples", sa.Integer(), nullable=False),
        sa.Column(
            "fired_event_id", sa.String(36), sa.ForeignKey("domain_events.event_id"), unique=True
        ),
        sa.Column("fired_gpu", sa.Text()),
        sa.CheckConstraint(
            "state IN ('waiting','notified','cancelled','expired','stopped')",
            name="ck_gpu_watches_state",
        ),
        sa.CheckConstraint(
            "version>0 AND expires_at>created_at AND updated_at>=created_at "
            "AND sample_seq>=0 AND samples>=0 AND length(fingerprint)=64",
            name="ck_gpu_watches_progress",
        ),
        sa.CheckConstraint(
            "(candidate_gpu IS NULL AND candidate_since IS NULL AND samples=0) OR "
            "(candidate_gpu IS NOT NULL AND candidate_since IS NOT NULL AND samples>0)",
            name="ck_gpu_watches_candidate",
        ),
        sa.CheckConstraint(
            "(state='notified' AND fired_event_id IS NOT NULL AND fired_gpu IS NOT NULL) OR "
            "(state<>'notified' AND fired_event_id IS NULL AND fired_gpu IS NULL)",
            name="ck_gpu_watches_notice",
        ),
    )
    op.create_index(
        "ix_gpu_watches_owner",
        "personal_gpu_watches",
        ["namespace", "owner_id", "created_at", "id"],
    )
    op.create_index(
        "ix_gpu_watches_waiting", "personal_gpu_watches", ["namespace", "state", "expires_at", "id"]
    )
    op.create_index(
        "uq_gpu_watches_waiting_node",
        "personal_gpu_watches",
        ["namespace", "owner_id", "node_id"],
        unique=True,
        postgresql_where=sa.text("state='waiting'"),
        sqlite_where=sa.text("state='waiting'"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM personal_gpu_watches")):
        raise RuntimeError("Retained GPU watches prevent downgrade")
    op.drop_index("uq_gpu_watches_waiting_node", table_name="personal_gpu_watches")
    op.drop_index("ix_gpu_watches_waiting", table_name="personal_gpu_watches")
    op.drop_index("ix_gpu_watches_owner", table_name="personal_gpu_watches")
    op.drop_table("personal_gpu_watches")
