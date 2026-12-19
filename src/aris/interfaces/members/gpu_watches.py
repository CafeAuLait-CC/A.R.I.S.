from collections.abc import Callable

from pydantic import ValidationError

from aris.core.access.sessions import CurrentSession, LoginSessionService
from aris.core.commands.budgets import transaction_budget
from aris.core.contracts import DomainError
from aris.modules.gpu_watches.schemas import GpuWatchQuery
from aris.modules.gpu_watches.service import GpuWatchService

GPU_WATCH_MEDIA_TYPE = "application/vnd.aris.gpu-watches+json"


class GpuWatchPortal:
    def __init__(self, login: LoginSessionService, service: GpuWatchService) -> None:
        if login.namespace != service.namespace:
            raise ValueError("GPU watch and portal workspaces differ")
        self.login, self.service = login, service
        self.delivery_state: Callable[[], str] = lambda: "manual"

    def nodes_for_session(self, session: CurrentSession) -> tuple[str, ...]:
        try:
            with self.service.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                owner, nodes = self.service.actor_nodes(db, session.subject)
                return nodes if owner == session.principal.user_id else ()
        except DomainError as error:
            if error.status == 403:
                return ()
            raise

    def read(self, token: str, payload: object) -> dict[str, object]:
        try:
            query = GpuWatchQuery.model_validate(payload)
        except ValidationError:
            raise DomainError("VALIDATION_ERROR", "Choose your GPU watch list", 422) from None
        before = self.login.current(token)
        page = self.service.page(before.subject, query)
        after = self.login.current(token)
        if before.subject != after.subject or before.principal.user_id != after.principal.user_id:
            raise DomainError("PERMISSION_DENIED", "GPU watch owner changed", 403)
        return {"page": page.model_dump(mode="json"), "delivery_state": self.delivery_state()}
