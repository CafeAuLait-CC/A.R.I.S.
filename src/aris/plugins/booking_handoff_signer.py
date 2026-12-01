"""Booking drafts use a distinct signing purpose from reminder drafts."""

import base64
import binascii
import hmac
import json

from pydantic import SecretStr

from aris.core.contracts import DomainError
from aris.plugins.booking_handoff_schemas import WorkflowBookingGrant
from aris.plugins.manifest import canonical


def invalid_booking_handoff() -> DomainError:
    return DomainError("PLUGIN_PROPOSAL_INVALID", "Prepare this booking suggestion again", 422)


class WorkflowBookingSigner:
    def __init__(self, key: SecretStr) -> None:
        material = key.get_secret_value().encode()
        if len(material) < 32:
            raise ValueError("Workflow booking drafts require the configured confirmation key")
        self._key = hmac.digest(material, b"aris.workflow.booking.handoff.v1", "sha256")

    def seal(self, grant: WorkflowBookingGrant) -> str:
        grant = WorkflowBookingGrant.model_validate(grant.model_dump(mode="json"))
        body = canonical(grant.model_dump(mode="json")).encode()
        encoded = base64.urlsafe_b64encode(body).rstrip(b"=").decode("ascii")
        token = encoded + "." + hmac.digest(self._key, encoded.encode(), "sha256").hex()
        if len(token) > 16384:
            raise invalid_booking_handoff()
        return token

    def read(self, token: str) -> WorkflowBookingGrant:
        try:
            if not 32 <= len(token) <= 16384:
                raise ValueError("Invalid draft length")
            body, signature = token.split(".")
            expected = hmac.digest(self._key, body.encode("ascii"), "sha256").hex()
            if not hmac.compare_digest(signature, expected):
                raise ValueError("Invalid draft signature")
            raw = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_", validate=True)
            grant = WorkflowBookingGrant.model_validate(json.loads(raw))
            if self.seal(grant) != token:
                raise ValueError("Noncanonical draft")
            return grant
        except (ValueError, TypeError, binascii.Error, UnicodeError, RecursionError):
            raise invalid_booking_handoff() from None
