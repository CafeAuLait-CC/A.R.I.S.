"""Bounded, administrator-only capability facts without exposing authentication records."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from aris.core.access.admin_schemas import IdentityNamespace, RoleName
from aris.core.access.schemas import AccessContract, AccessScope, PermissionName


class CapabilityQuery(AccessContract):
    user_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8)
    permissions: tuple[PermissionName, ...] = Field(min_length=1, max_length=16)
    role_names: tuple[RoleName, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def unique_selection(self) -> "CapabilityQuery":
        if any(
            len(values) != len(set(values))
            for values in (self.user_ids, self.permissions, self.role_names)
        ):
            raise ValueError("Capability selections must be distinct")
        return self


class CapabilityMember(AccessContract):
    user_id: UUID
    display_name: str
    status: Literal["active", "suspended"]


class CapabilityBinding(AccessContract):
    user_id: UUID
    role_name: RoleName
    scope: AccessScope
    permissions: tuple[PermissionName, ...] = Field(max_length=16)


class CapabilityRole(AccessContract):
    role_name: RoleName
    permissions: tuple[PermissionName, ...] = Field(max_length=64)


class CapabilityDirectory(AccessContract):
    namespace: IdentityNamespace
    revision: int = Field(ge=1)
    members: tuple[CapabilityMember, ...] = Field(max_length=8)
    bindings: tuple[CapabilityBinding, ...] = Field(max_length=256)
    roles: tuple[CapabilityRole, ...] = Field(max_length=8)
