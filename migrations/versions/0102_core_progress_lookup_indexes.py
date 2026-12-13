"""Index exact Core selectors without changing data, policy or retirement authority."""

from alembic import op

revision = "0102"
down_revision = "0101"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_domain_events_type_aggregate", "domain_events", ("event_type", "aggregate_id")),
    ("ix_domain_events_causation", "domain_events", ("causation_id",)),
    ("ix_audit_logs_action_target", "audit_logs", ("action", "target")),
)


def budget() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '4s'")
        op.execute("SET LOCAL statement_timeout = '30s'")


def upgrade() -> None:
    budget()
    for name, table, columns in INDEXES:
        op.create_index(name, table, list(columns), unique=False)


def downgrade() -> None:
    budget()
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
