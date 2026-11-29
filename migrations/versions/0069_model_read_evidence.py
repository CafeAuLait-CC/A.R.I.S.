"""Retain bounded, owner-scoped read evidence beside a model answer."""

import sqlalchemy as sa
from alembic import op

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "model_runs",
        sa.Column(
            "result_details",
            sa.Text(),
            sa.CheckConstraint(
                "length(result_details)>=2 AND length(result_details)<=196608",
                name="ck_model_run_details",
            ),
            nullable=False,
            server_default="{}",
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM model_runs WHERE result_details<>'{}'")):
        raise RuntimeError("Captured model read evidence prevents downgrade")
    op.drop_column("model_runs", "result_details")
