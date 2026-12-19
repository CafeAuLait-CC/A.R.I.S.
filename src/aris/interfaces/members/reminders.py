from collections.abc import Callable

from pydantic import ValidationError

from aris.core.access.sessions import CurrentSession, LoginSessionService
from aris.core.commands.budgets import transaction_budget
from aris.core.contracts import DomainError
from aris.modules.reminders.schemas import ReminderPage, ReminderQuery
from aris.modules.reminders.service import ReminderService

REMINDER_MEDIA_TYPE = "application/vnd.aris.reminders+json"


class ReminderPortal:
    def __init__(self, login: LoginSessionService, service: ReminderService) -> None:
        if login.namespace != service.namespace:
            raise ValueError("Reminder and portal workspaces differ")
        self.login, self.service = login, service
        self.delivery_state: Callable[[], str] = lambda: "not_started"

    def available_for_session(self, session: CurrentSession) -> bool:
        try:
            with self.service.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                return self.service.actor(db, session.subject) == session.principal.user_id
        except DomainError as error:
            if error.status == 403:
                return False
            raise

    def read(self, token: str, payload: object) -> dict[str, object]:
        try:
            query = ReminderQuery.model_validate(payload)
        except ValidationError:
            raise DomainError("VALIDATION_ERROR", "Choose your reminder list", 422) from None
        before = self.login.current(token)
        page: ReminderPage = self.service.read(before.subject, query)
        after = self.login.current(token)
        if before.subject != after.subject or before.principal.user_id != after.principal.user_id:
            raise DomainError("PERMISSION_DENIED", "Reminder owner changed", 403)
        return {"page": page.model_dump(mode="json"), "delivery_state": self.delivery_state()}
