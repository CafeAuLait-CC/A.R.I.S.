"""Forward original Slack authentication only to the explicit loopback model gateway."""

import json
from typing import Literal

import httpx

from aris.core.contracts import DomainError
from aris.interfaces.slack.assistant_contracts import BRIDGE_PREFIX
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.schemas import SlackReply


class SlackAssistantRelay:
    def __init__(self, origin: str, transport: httpx.BaseTransport | None = None) -> None:
        validated = SlackSettings(_env_file=None, assistant_relay_url=origin).assistant_relay_url
        assert validated is not None
        self.origin, self.transport = validated, transport

    def forward(
        self,
        body: bytes,
        timestamp: str | None,
        signature: str | None,
        kind: Literal["commands", "events"],
        *,
        content_type: str,
    ) -> SlackReply:
        try:
            with httpx.Client(
                timeout=httpx.Timeout(2.0, connect=0.3),
                trust_env=False,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                with client.stream(
                    "POST",
                    self.origin + BRIDGE_PREFIX + "/" + kind,
                    content=body,
                    headers={
                        "Content-Type": content_type,
                        "X-Slack-Request-Timestamp": timestamp or "",
                        "X-Slack-Signature": signature or "",
                    },
                ) as response:
                    data = bytearray()
                    for chunk in response.iter_bytes():
                        data.extend(chunk)
                        if len(data) > 65536:
                            raise ValueError("bridge reply too large")
                    if response.status_code != 200:
                        raise ValueError("bridge rejected")
                    value = json.loads(data)
                    if not isinstance(value, dict):
                        raise ValueError("bridge reply differs")
                    return SlackReply(value)
        except (httpx.HTTPError, ValueError):
            raise DomainError(
                "MODEL_UNAVAILABLE",
                "The assistant is temporarily unavailable. "
                "Use /gpu status, /gpu mine or /gpu usage, or open the portal.",
                503,
            ) from None
