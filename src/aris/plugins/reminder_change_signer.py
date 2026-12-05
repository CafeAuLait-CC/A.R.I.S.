"""A separate signing purpose keeps old creation and new change receipts distinct."""

import base64
import binascii
import hmac
import json

from pydantic import SecretStr

from aris.plugins.handoff_signer import invalid_handoff
from aris.plugins.manifest import canonical
from aris.plugins.reminder_change_schemas import WorkflowReminderChangeGrant


class WorkflowReminderChangeSigner:
    def __init__(self, key: SecretStr) -> None:
        material = key.get_secret_value().encode()
        if len(material) < 32:
            raise ValueError("Workflow changes require the configured confirmation key")
        self._key = hmac.digest(material, b"aris.workflow.reminder-change.handoff.v1", "sha256")

    def seal(self, grant: WorkflowReminderChangeGrant) -> str:
        grant = WorkflowReminderChangeGrant.model_validate(grant.model_dump(mode="json"))
        encoded = (
            base64.urlsafe_b64encode(canonical(grant.model_dump(mode="json")).encode())
            .rstrip(b"=")
            .decode("ascii")
        )
        token = encoded + "." + hmac.digest(self._key, encoded.encode(), "sha256").hex()
        if len(token) > 16384:
            raise invalid_handoff()
        return token

    def read(self, token: str) -> WorkflowReminderChangeGrant:
        try:
            if not 32 <= len(token) <= 16384:
                raise ValueError("Invalid reminder change handoff length")
            body, signature = token.split(".")
            expected = hmac.digest(self._key, body.encode("ascii"), "sha256").hex()
            if not hmac.compare_digest(signature, expected):
                raise ValueError("Invalid reminder change signature")
            raw = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_", validate=True)
            grant = WorkflowReminderChangeGrant.model_validate(json.loads(raw))
            if self.seal(grant) != token:
                raise ValueError("Noncanonical reminder change handoff")
            return grant
        except (ValueError, TypeError, binascii.Error, UnicodeError, RecursionError):
            raise invalid_handoff() from None
