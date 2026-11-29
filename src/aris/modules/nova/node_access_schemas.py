"""Explicit administrator choices of member reservation nodes, never arbitrary permissions."""

from uuid import UUID

from pydantic import Field, model_validator

from aris.core.access.schemas import AccessContract, Identifier


class NodeAccessSelection(AccessContract):
    user_id: UUID
    node_ids: tuple[Identifier, ...] = Field(max_length=8)
    expected_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def canonical_nodes(self) -> "NodeAccessSelection":
        if self.node_ids != tuple(sorted(set(self.node_ids))):
            raise ValueError("Select distinct nodes in canonical order")
        return self


class ManageNodeReservationAccess(AccessContract):
    expected_revision: int = Field(ge=1, strict=True)
    policy_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    changes: tuple[NodeAccessSelection, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique_members(self) -> "ManageNodeReservationAccess":
        if len({v.user_id for v in self.changes}) != len(self.changes):
            raise ValueError("Select each member once")
        return self


class MemberNodePermission(AccessContract):
    node_id: Identifier
    can_create: bool
    can_extend: bool
    selected: bool
    editable: bool
    other_roles: tuple[str, ...] = Field(max_length=32)


class MemberNodeAccess(AccessContract):
    user_id: UUID
    display_name: str
    active: bool
    nodes: tuple[MemberNodePermission, ...] = Field(max_length=8)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class NodeReservationAccessView(AccessContract):
    revision: int = Field(ge=1)
    policy_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    node_ids: tuple[Identifier, ...] = Field(min_length=1, max_length=8)
    members: tuple[MemberNodeAccess, ...] = Field(min_length=1, max_length=8)
