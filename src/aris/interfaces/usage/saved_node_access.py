"""Saved administrative report tools require both current global and node access."""

from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.commands.schemas import ActorContext
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader


def require_saved_node_access(
    reader: CoverageScheduleReader, db: Session, actor: ActorContext, node: str
) -> None:
    reader.access.require_in_transaction(
        db,
        AccessRequest(
            user_id=actor.actor_id,
            permission="identity.manage",
            scope=AccessScope(type="global", id="*"),
        ),
    )
    reader.require_report_in_transaction(db, actor, node, "node")
