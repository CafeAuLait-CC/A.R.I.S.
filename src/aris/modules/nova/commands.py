from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.modules.nova.administration import ReservationAdministrationService
from aris.modules.nova.extension import ReservationExtensionService
from aris.modules.nova.reservation_schemas import (
    AdministrativeReservationChange,
    CancelReservation,
    CreateReservation,
    ExtendReservation,
    ReleaseReservation,
    RescheduleReservation,
    ShortenReservation,
)
from aris.modules.nova.reservation_service import ReservationService


class CreateReservationCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="reservation.create", required_permission="reservation.create"
    )

    def __init__(self, reservations: ReservationService) -> None:
        self.reservations = reservations

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return CreateReservation.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        request = CreateReservation.model_validate(parameters)
        return self.reservations.target_scope(session, request.gpu_uuid)

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.reservations.create_in_transaction(
            session, execution, principal, CreateReservation.model_validate(parameters)
        ).model_dump(mode="json")


class CancelReservationCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="reservation.cancel", required_permission="reservation.cancel_own"
    )

    def __init__(self, reservations: ReservationService) -> None:
        self.reservations = reservations

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return CancelReservation.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.reservations.cancel_in_transaction(
            session, execution, principal, CancelReservation.model_validate(parameters)
        ).model_dump(mode="json")


class ReleaseReservationCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="reservation.release", required_permission="reservation.release_own"
    )

    def __init__(self, reservations: ReservationService) -> None:
        self.reservations = reservations

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return ReleaseReservation.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.reservations.release_in_transaction(
            session, execution, principal, ReleaseReservation.model_validate(parameters)
        ).model_dump(mode="json")


class ShortenReservationCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="reservation.shorten", required_permission="reservation.release_own"
    )

    def __init__(self, reservations: ReservationService) -> None:
        self.reservations = reservations

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return ShortenReservation.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.reservations.shorten_in_transaction(
            session, execution, principal, ShortenReservation.model_validate(parameters)
        ).model_dump(mode="json")


class ExtendReservationCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="reservation.extend", required_permission="reservation.extend_own"
    )

    def __init__(self, extensions: ReservationExtensionService) -> None:
        self.extensions = extensions

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return ExtendReservation.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.extensions.extend_in_transaction(
            session, execution, principal, ExtendReservation.model_validate(parameters)
        ).model_dump(mode="json")


class RescheduleReservationCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="reservation.reschedule", required_permission="reservation.extend_own"
    )

    def __init__(self, extensions: ReservationExtensionService) -> None:
        self.extensions = extensions

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return RescheduleReservation.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.extensions.reschedule_in_transaction(
            session, execution, principal, RescheduleReservation.model_validate(parameters)
        ).model_dump(mode="json")


class CancelAnyReservationCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="reservation.cancel_any", required_permission="reservation.cancel_any"
    )

    def __init__(self, administration: ReservationAdministrationService) -> None:
        self.administration = administration

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return AdministrativeReservationChange.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.administration.cancel_in_transaction(
            session,
            execution,
            principal,
            AdministrativeReservationChange.model_validate(parameters),
        ).model_dump(mode="json")


class ReleaseAnyReservationCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="reservation.release_any", required_permission="reservation.release_any"
    )

    def __init__(self, administration: ReservationAdministrationService) -> None:
        self.administration = administration

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return AdministrativeReservationChange.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.administration.release_in_transaction(
            session,
            execution,
            principal,
            AdministrativeReservationChange.model_validate(parameters),
        ).model_dump(mode="json")
