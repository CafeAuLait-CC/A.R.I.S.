"""Explicit booking rules and known maintenance; no invented future coverage."""

from pathlib import Path

from pydantic import Field, model_validator

from aris.apps.composition.m2 import load_m2_config
from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract
from aris.modules.nova.availability_schemas import BasicReservationRules, MaintenanceCoverage
from aris.modules.nova.policy_enforcement_schemas import PolicyEnforcementRuntime
from aris.modules.nova.policy_enforcement_support import validate_enforcement_runtime


class PortalBookingConfig(AccessContract):
    rules: BasicReservationRules
    maintenance: tuple[MaintenanceCoverage, ...] = Field(min_length=1, max_length=100)
    authority_ref: Path | None = Field(default=None, repr=False)
    enforcement_runtime: PolicyEnforcementRuntime | None = None
    maintenance_calendar: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def distinct_targets(self) -> "PortalBookingConfig":
        if len({item.gpu_uuid for item in self.maintenance}) != len(self.maintenance):
            raise ValueError("Portal booking requires distinct maintenance targets")
        if (
            self.enforcement_runtime is not None
            and validate_enforcement_runtime(self.enforcement_runtime).rules != self.rules
        ):
            raise ValueError("Portal booking and formal reservation limits differ")
        return self


def validate_booking_authority(
    booking: PortalBookingConfig,
    namespace: IdentityNamespace,
    *,
    require_reference: bool,
) -> None:
    """All adapters must use the same explicit Nova configuration.

    This verifies startup configuration, not a live worker's cached settings.
    Coordinated activation must also restart the existing command executors.
    """
    if booking.authority_ref is None:
        if require_reference:
            raise ValueError("Portal booking requires the shared Nova runtime reference")
        return
    if booking.authority_ref.suffix != ".json":
        raise ValueError("Shared Nova authority requires its private JSON configuration")
    shared = load_m2_config(booking.authority_ref)
    if (
        shared.namespace != namespace
        or shared.maintenance_calendar != booking.maintenance_calendar
        or shared.enforcement_runtime != booking.enforcement_runtime
        or shared.rules != booking.rules
        or {item.gpu_uuid: item.fingerprint for item in shared.maintenance}
        != {item.gpu_uuid: item.fingerprint for item in booking.maintenance}
        or not {"reservation.create", "reservation.extend"} <= set(shared.commands)
    ):
        raise ValueError("Portal booking and the shared Nova runtime differ")
