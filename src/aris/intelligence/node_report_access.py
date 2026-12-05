"""Captured node-statistics text retains its current-access obligations across dialogue branches."""

from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from pydantic import Field, TypeAdapter
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService

if TYPE_CHECKING:
    from aris.intelligence.model_evidence import ModelReadEvidence

NodeReportScope = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S+$")]
_NODE = TypeAdapter(NodeReportScope)
_NODES = TypeAdapter(tuple[NodeReportScope, ...])
NODE_REPORT_TOOL = "lyra.reports.weekly.node"
COMBINED_NODE_REPORT_TOOL = "lyra.reports.weekly.combined.node"
NODE_REPORT_SCOPES = {
    NODE_REPORT_TOOL: "saved_node_week",
    "lyra.reports.daily.node": "saved_node_day",
    COMBINED_NODE_REPORT_TOOL: "saved_combined_node_week",
}
RESTRICTED_SOURCE_ANSWER = "当前权限已变更，无法查看这条节点统计回答。请新建对话继续。"


def captured_node_reports(evidence: tuple["ModelReadEvidence", ...]) -> tuple[str, ...]:
    nodes: set[str] = set()
    for item in evidence:
        if item.tool in NODE_REPORT_SCOPES and item.facts is not None:
            if item.facts.get("assessment_scope") != NODE_REPORT_SCOPES[item.tool]:
                raise ValueError("Node report facts require their exact source scope")
            if item.tool == COMBINED_NODE_REPORT_TOOL:
                selected = _NODES.validate_python(item.facts.get("node_ids"))
                if not 2 <= len(selected) <= 8 or tuple(sorted(set(selected))) != selected:
                    raise ValueError("Combined facts require their exact selected node scopes")
                nodes.update(selected)
            else:
                nodes.add(_NODE.validate_python(item.facts.get("node_id")))
    return tuple(sorted(nodes))


def require_node_reports(
    access: AccessService, db: Session, owner: UUID, scopes: tuple[str, ...]
) -> None:
    if not scopes:
        return
    access.require_in_transaction(
        db,
        AccessRequest(
            user_id=owner, permission="identity.manage", scope=AccessScope(type="global", id="*")
        ),
    )
    for node in scopes:
        access.require_in_transaction(
            db,
            AccessRequest(
                user_id=owner, permission="usage.read_all", scope=AccessScope(type="node", id=node)
            ),
        )
