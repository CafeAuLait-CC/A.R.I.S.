"""Explicit opaque browser sessions; identity and grants remain current database facts."""

import hashlib
import hmac
import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pydantic import AwareDatetime, Field, SecretStr, ValidationError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_repo import AccessAdministrationRepository
from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.password_repo import PasswordRepository
from aris.core.access.schemas import AccessContract, ExternalSubject, UserPrincipal
from aris.core.access.service import AccessService
from aris.core.access.session_models import LoginSession
from aris.core.access.session_repo import LoginRepository
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.contracts import DomainError
from aris.core.time import utc


def secret_digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def csrf_token(session_token: str) -> str:
    return hmac.new(session_token.encode(), b"aris-member-csrf-v1", hashlib.sha256).hexdigest()


class SessionGrant(AccessContract):
    token: SecretStr = Field(repr=False)
    csrf: SecretStr = Field(repr=False)
    principal: UserPrincipal
    subject: ExternalSubject
    expires_at: AwareDatetime
    max_age: int | None


class CurrentSession(AccessContract):
    remember: bool = False
    principal: UserPrincipal
    subject: ExternalSubject
    expires_at: AwareDatetime
    csrf: SecretStr = Field(repr=False)


class BrowserLogin(AccessContract):
    issued_at: AwareDatetime
    expires_at: AwareDatetime
    current: bool


class BrowserLogins(AccessContract):
    sessions: tuple[BrowserLogin, ...] = Field(min_length=1, max_length=21)
    has_more: bool


def authentication_required() -> DomainError:
    return DomainError("PERMISSION_DENIED", "Please sign in to continue", 401)


class LoginSessionService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        legacy_credentials: Mapping[str, ExternalSubject],
        *,
        reserved_digests: Sequence[str] = (),
        password_only: bool = False,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.sessions, self.namespace = sessions, namespace
        self.access = AccessService(sessions)
        self.legacy = dict(legacy_credentials)
        if password_only and self.legacy:
            raise ValueError("Password-only login cannot bind legacy credentials")
        self.password_only = password_only
        self.reserved = frozenset(reserved_digests) | frozenset(self.legacy)
        self.clock = clock or (lambda: datetime.now(UTC))
        if any(
            len(digest) != 64
            or (subject.provider, subject.namespace) != (namespace.provider, namespace.namespace)
            for digest, subject in self.legacy.items()
        ):
            raise ValueError("legacy login bindings require one explicit namespace")

    def now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("login clock requires a timezone")
        return utc(value)

    @staticmethod
    def _raw(value: str | None) -> str:
        if (
            value is None
            or not 32 <= len(value) <= 256
            or not value.isascii()
            or not value.isprintable()
            or any(character.isspace() for character in value)
        ):
            raise authentication_required()
        return value

    def login(
        self, credential: SecretStr, *, remember: bool, request_id: str | None = None
    ) -> SessionGrant:
        if self.password_only:
            raise authentication_required()
        candidate = secret_digest(self._raw(credential.get_secret_value()))
        try:
            with self.sessions.begin() as session:
                repo = LoginRepository(session)
                stored = repo.credential(candidate)
                generation = None
                if stored is not None:
                    account = PasswordRepository(session).user_account(stored.user_id)
                    if account is not None and account.password_hash is not None:
                        raise authentication_required()
                    if stored.disabled_at is not None or not hmac.compare_digest(
                        stored.token_digest, candidate
                    ):
                        raise authentication_required()
                    identity = repo.login_identity(stored.user_id, self.namespace)
                    generation = stored.generation
                    subject = (
                        ExternalSubject(
                            provider=identity.provider,
                            namespace=identity.namespace,
                            external_id=identity.external_id,
                        )
                        if identity is not None
                        else None
                    )
                else:
                    subject = None
                    for expected, bound_subject in self.legacy.items():
                        if hmac.compare_digest(expected, candidate):
                            subject = bound_subject
                    identity = repo.identity(subject) if subject is not None else None
                    if identity is not None and repo.user_credential(identity.user_id) is not None:
                        raise authentication_required()
                if identity is None or subject is None:
                    raise authentication_required()
                principal = self.access.resolve_external_in_transaction(session, subject)
                if principal is None:
                    raise authentication_required()
                return self.grant_in_transaction(
                    session,
                    subject,
                    candidate,
                    generation,
                    remember=remember,
                    request_id=request_id,
                )
        except DBAPIError:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Login is unavailable", 503) from None

    def grant_in_transaction(
        self,
        session: Session,
        subject: ExternalSubject,
        candidate: str,
        generation: int | None,
        *,
        remember: bool,
        request_id: str | None = None,
    ) -> SessionGrant:
        repo = LoginRepository(session)
        identity = repo.identity(subject)
        principal = self.access.resolve_external_in_transaction(session, subject)
        if identity is None or principal is None:
            raise authentication_required()
        self._password_ready(session, identity.user_id)
        credential = repo.user_credential(identity.user_id)
        if generation is None:
            if self.legacy.get(candidate) != subject or credential is not None:
                raise authentication_required()
        elif (
            credential is None
            or credential.disabled_at is not None
            or credential.generation != generation
            or not hmac.compare_digest(credential.token_digest, candidate)
        ):
            raise authentication_required()
        now = self.now()
        token = secrets.token_urlsafe(32)
        csrf = csrf_token(token)
        seconds = 7 * 86400 if remember else 8 * 3600
        expires = now + timedelta(seconds=seconds)
        session.add(
            LoginSession(
                token_digest=secret_digest(token),
                user_id=identity.user_id,
                identity_id=identity.id,
                credential_generation=generation,
                credential_digest=candidate,
                csrf_digest=secret_digest(csrf),
                issued_at=now,
                expires_at=expires,
            )
        )
        session.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(principal.user_id),
                action="access.session.started",
                target="member-login",
                request_id=request_id or str(uuid4()),
                recorded_at=now,
                changes={"remember": remember, "expires_at": expires.isoformat()},
            )
        )
        session.flush()
        return SessionGrant(
            token=token,
            csrf=csrf,
            principal=principal,
            subject=subject,
            expires_at=expires,
            max_age=seconds if remember else None,
        )

    def _password_ready(self, session: Session, user_id: str) -> None:
        if self.password_only:
            account = PasswordRepository(session).user_account(user_id)
            if account is None or account.password_hash is None:
                raise authentication_required()

    def current(self, token: str | None, csrf: str | None = None) -> CurrentSession:
        raw = self._raw(token)
        try:
            with self.sessions() as session, session.no_autoflush:
                return self._current_in_transaction(session, raw, csrf)[0]
        except DBAPIError:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Login is unavailable", 503) from None

    def _current_in_transaction(
        self, session: Session, raw: str, csrf: str | None = None
    ) -> tuple[CurrentSession, LoginSession]:
        repo = LoginRepository(session)
        current = repo.current_identity(secret_digest(raw), self.now(), self.namespace)
        if current is None:
            raise authentication_required()
        stored, identity, credential, user = current
        if identity.id != stored.identity_id:
            raise authentication_required()
        self._password_ready(session, user.id)
        subject = ExternalSubject(
            provider=identity.provider,
            namespace=identity.namespace,
            external_id=identity.external_id,
        )
        if stored.credential_generation is None:
            if self.legacy.get(stored.credential_digest) != subject or credential is not None:
                raise authentication_required()
        else:
            if (
                credential is None
                or credential.disabled_at is not None
                or credential.generation != stored.credential_generation
                or not hmac.compare_digest(credential.token_digest, stored.credential_digest)
            ):
                raise authentication_required()
        expected_csrf = csrf_token(raw)
        if not hmac.compare_digest(stored.csrf_digest, secret_digest(expected_csrf)):
            raise authentication_required()
        if csrf is not None and (
            len(csrf) != 64 or not hmac.compare_digest(stored.csrf_digest, secret_digest(csrf))
        ):
            raise DomainError("PERMISSION_DENIED", "The page token is invalid", 403)
        try:
            principal = UserPrincipal(
                user_id=user.id, display_name=user.display_name, timezone=user.timezone
            )
        except ValidationError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Identity configuration is invalid", 503
            ) from None
        view = CurrentSession(
            principal=principal,
            subject=subject,
            expires_at=utc(stored.expires_at),
            remember=utc(stored.expires_at) - utc(stored.issued_at) == timedelta(days=7),
            csrf=expected_csrf,
        )
        return view, stored

    def browser_logins(self, token: str | None) -> BrowserLogins:
        raw = self._raw(token)
        try:
            with self.sessions() as session, session.no_autoflush:
                transaction_budget(session, 1000, 1000, 5000)
                _, stored = self._current_in_transaction(session, raw)
                others = LoginRepository(session).other_sessions(stored, self.now())
                return BrowserLogins(
                    sessions=(
                        BrowserLogin(
                            issued_at=utc(stored.issued_at),
                            expires_at=utc(stored.expires_at),
                            current=True,
                        ),
                        *(
                            BrowserLogin(issued_at=utc(start), expires_at=utc(end), current=False)
                            for start, end in others[:20]
                        ),
                    ),
                    has_more=len(others) > 20,
                )
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Login information is temporarily unavailable", 503
            ) from None

    def logout_others(self, token: str | None, *, request_id: str | None = None) -> int:
        raw = self._raw(token)
        try:
            with self.sessions.begin() as session:
                transaction_budget(session, 1000, 1000, 5000)
                AccessAdministrationRepository(session).lock_directory()
                current, stored = self._current_in_transaction(session, raw)
                now = self.now()
                count = LoginRepository(session).revoke_other_sessions(stored, now)
                session.add(
                    AuditEntry(
                        id=str(uuid4()),
                        actor=str(current.principal.user_id),
                        action="access.session.others_ended",
                        target="member-login",
                        request_id=request_id or str(uuid4()),
                        recorded_at=now,
                        changes={"revoked_count": count},
                    )
                )
                return count
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Other sessions could not be signed out", 503
            ) from None

    def logout(self, token: str | None, *, request_id: str | None = None) -> None:
        raw = self._raw(token)
        with self.sessions.begin() as session:
            record = LoginRepository(session).current(secret_digest(raw), self.now())
            if record is not None:
                record.revoked_at = self.now()
                session.add(
                    AuditEntry(
                        id=str(uuid4()),
                        actor=record.user_id,
                        action="access.session.ended",
                        target="member-login",
                        request_id=request_id or str(uuid4()),
                        recorded_at=self.now(),
                        changes={},
                    )
                )


class SessionBearerAuthenticator:
    development_only = True
    browser_sessions = True

    def __init__(self, service: LoginSessionService) -> None:
        self.service = service

    def ensure_distinct_credentials(self, reserved_tokens: Sequence[SecretStr]) -> None:
        if any(
            secret_digest(value.get_secret_value()) in self.service.legacy
            for value in reserved_tokens
        ):
            raise ValueError("login credentials must be distinct from reserved credentials")

    def authenticate(self, authorization: str | None) -> ExternalSubject:
        parts = authorization.split(" ") if authorization else []
        if len(parts) != 2 or parts[0] != "Bearer":
            raise authentication_required()
        return self.service.current(parts[1]).subject
