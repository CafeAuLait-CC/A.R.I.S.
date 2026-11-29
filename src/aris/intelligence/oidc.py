"""Fixed-issuer OIDC verification; discovery never controls the inference origin."""

import json
import secrets
from collections.abc import Callable
from threading import Lock
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt
from pydantic import SecretStr

ISSUER = "https://auth.openai.com"
DISCOVERY = ISSUER + "/.well-known/openid-configuration"
JWKS = ISSUER + "/.well-known/jwks.json"


class OAuthUnavailable(Exception):
    """Provider-independent error text; no URLs, token bodies or claims are exposed."""

    def __init__(self, message: str, *, code: str = "authorization_failed") -> None:
        super().__init__(message)
        self.code = code


def bounded_json(response: httpx.Response) -> dict[str, Any]:
    if response.status_code != 200 or len(response.content) > 131072:
        raise OAuthUnavailable("ChatGPT authorization is unavailable")
    try:
        value = json.loads(response.content)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, UnicodeError):
        raise OAuthUnavailable("ChatGPT authorization returned an invalid response") from None


class OpenAIOIDC:
    def __init__(self, client: httpx.Client, *, clock: Callable[[], float] = monotonic) -> None:
        self.client = client
        self.clock = clock
        self._keys: dict[str, jwt.PyJWK] = {}
        self._loaded: float | None = None
        self._lock = Lock()

    def _reload(self) -> None:
        document = bounded_json(self.client.get(JWKS, timeout=10, follow_redirects=False))
        raw_keys = document.get("keys")
        if not isinstance(raw_keys, list) or not 1 <= len(raw_keys) <= 64:
            raise OAuthUnavailable("ChatGPT signing keys are unavailable")
        keys = {}
        try:
            for key in raw_keys:
                if (
                    not isinstance(key, dict)
                    or key.get("kty") != "RSA"
                    or key.get("use", "sig") != "sig"
                    or key.get("alg", "RS256") != "RS256"
                ):
                    continue
                kid = key.get("kid")
                if not isinstance(kid, str) or not kid or kid in keys:
                    raise ValueError
                keys[kid] = jwt.PyJWK.from_dict(key, algorithm="RS256")
        except (ValueError, jwt.PyJWTError):
            raise OAuthUnavailable("ChatGPT signing keys are invalid") from None
        if not keys:
            raise OAuthUnavailable("ChatGPT signing keys are unavailable")
        self._keys, self._loaded = keys, self.clock()

    def validate(
        self, token: SecretStr, client_id: str, *, nonce: SecretStr | None
    ) -> dict[str, Any]:
        encoded = token.get_secret_value()
        if len(encoded) > 32768:
            raise OAuthUnavailable("ChatGPT identity token is invalid")
        try:
            header = jwt.get_unverified_header(encoded)
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
                raise ValueError
            kid = header["kid"]
            with self._lock:
                if (
                    self._loaded is None
                    or self.clock() - self._loaded >= 300
                    or kid not in self._keys
                ):
                    self._reload()
                key = self._keys.get(kid)
            if key is None:
                raise ValueError
            claims = jwt.decode(
                encoded,
                key.key,
                algorithms=["RS256"],
                issuer=ISSUER,
                audience=client_id,
                leeway=30,
                options={"require": ["iss", "aud", "exp", "iat", "sub"]},
            )
            if (
                not isinstance(claims.get("sub"), str)
                or not claims["sub"]
                or len(claims["sub"]) > 256
                or (
                    nonce is not None
                    and (
                        not isinstance(claims.get("nonce"), str)
                        or not secrets.compare_digest(
                            claims["nonce"].encode(), nonce.get_secret_value().encode()
                        )
                    )
                )
            ):
                raise ValueError
            # OIDC binds multiple audiences to the authorized party.
            audience = claims.get("aud")
            if (
                (isinstance(audience, list) and len(audience) > 1) or claims.get("azp") is not None
            ) and claims.get("azp") != client_id:
                raise ValueError
            return claims
        except (ValueError, jwt.PyJWTError, httpx.HTTPError):
            raise OAuthUnavailable(
                "ChatGPT identity could not be verified", code="identity_verification"
            ) from None

    def revocation_endpoint(self) -> str:
        document = bounded_json(self.client.get(DISCOVERY, timeout=10, follow_redirects=False))
        endpoint = document.get("revocation_endpoint")
        if not isinstance(endpoint, str) or document.get("issuer") != ISSUER:
            raise OAuthUnavailable("ChatGPT revocation is unavailable")
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "auth.openai.com"
            or parsed.port not in {None, 443}
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise OAuthUnavailable("ChatGPT revocation endpoint is invalid")
        return endpoint
