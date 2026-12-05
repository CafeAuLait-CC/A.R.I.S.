import hmac
from datetime import UTC, datetime

from aris.core.config import Settings
from aris.core.contracts import DomainError


def require_read(settings: Settings, authorization: str | None) -> None:
    expected = settings.read_token.get_secret_value()
    if not expected or not hmac.compare_digest(
        (authorization or "").encode(), f"Bearer {expected}".encode()
    ):
        raise DomainError("PERMISSION_DENIED", "Read credentials required", 401)


def require_agent(
    settings: Settings,
    agent_id: str,
    node_id: str,
    token: str | None,
    *,
    now: datetime | None = None,
) -> None:
    credential = settings.agent_credentials.get(agent_id)
    accepted = False
    if credential is not None:
        supplied = (token or "").encode()
        accepted = hmac.compare_digest(supplied, credential.token.get_secret_value().encode())
        previous = credential.previous_token
        if previous is not None:
            at = now if now is not None else datetime.now(UTC)
            if at.tzinfo is None or at.utcoffset() is None:
                raise ValueError("Agent authentication clock requires a timezone")
            matches_previous = hmac.compare_digest(
                supplied, previous.token.get_secret_value().encode()
            )
            accepted |= matches_previous and at < previous.expires_at
    if credential is None or not accepted:
        raise DomainError("PERMISSION_DENIED", "Invalid agent credentials", 401)
    if credential.node_id != node_id:
        raise DomainError("PERMISSION_DENIED", "Agent cannot report for this node", 403)
