"""Scope-bound portal commands cannot be claimed by legacy global administration workers."""

from pydantic import JsonValue

from aris.core.commands.schemas import CommandDefinition
from aris.modules.nova.administration import ReservationAdministrationService
from aris.modules.nova.commands import CancelAnyReservationCommand, ReleaseAnyReservationCommand


class _ScopedAdministration:
    administration: ReservationAdministrationService

    def _bind(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        boundary = self.administration.boundary
        if boundary is None or parameters.get("boundary_fingerprint") != boundary.fingerprint:
            raise ValueError("Administrative scope changed; read reservations again")
        return parameters


class CancelWorkspaceReservationCommand(_ScopedAdministration, CancelAnyReservationCommand):
    definition = CommandDefinition(
        name="reservation.admin_cancel",
        required_permission="reservation.cancel_any",
        requires_confirmation=True,
    )

    def __init__(self, administration: ReservationAdministrationService) -> None:
        if administration.boundary is None:
            raise ValueError("Workspace administration requires its explicit boundary")
        super().__init__(administration)

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._bind(super().normalize(parameters))


class ReleaseWorkspaceReservationCommand(_ScopedAdministration, ReleaseAnyReservationCommand):
    definition = CommandDefinition(
        name="reservation.admin_release",
        required_permission="reservation.release_any",
        requires_confirmation=True,
    )

    def __init__(self, administration: ReservationAdministrationService) -> None:
        if administration.boundary is None:
            raise ValueError("Workspace administration requires its explicit boundary")
        super().__init__(administration)

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._bind(super().normalize(parameters))
