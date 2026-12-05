import secrets
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.models import ExternalIdentity, User
from aris.core.access.password_repo import PasswordRepository
from aris.core.access.schemas import ExternalSubject
from aris.core.access.session_models import LoginCredential, LoginSession


class LoginRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def credential(self, digest: str) -> LoginCredential | None:
        return self.session.scalar(
            select(LoginCredential).where(LoginCredential.token_digest == digest)
        )

    def user_credential(self, user_id: str) -> LoginCredential | None:
        return self.session.get(LoginCredential, user_id, populate_existing=True)

    def credentials_for(self, users: tuple[str, ...]) -> dict[str, LoginCredential]:
        return {
            row.user_id: row
            for row in self.session.scalars(
                select(LoginCredential).where(LoginCredential.user_id.in_(users))
            )
        }

    def identity(self, subject: ExternalSubject) -> ExternalIdentity | None:
        return self.session.scalar(
            select(ExternalIdentity)
            .join(User, User.id == ExternalIdentity.user_id)
            .where(
                ExternalIdentity.provider == subject.provider,
                ExternalIdentity.namespace == subject.namespace,
                ExternalIdentity.external_id == subject.external_id,
                User.status == "active",
            )
        )

    def login_identity(self, user_id: str, namespace: IdentityNamespace) -> ExternalIdentity | None:
        rows = self.session.scalars(
            select(ExternalIdentity)
            .join(User, User.id == ExternalIdentity.user_id)
            .where(
                ExternalIdentity.user_id == user_id,
                ExternalIdentity.provider == namespace.provider,
                ExternalIdentity.namespace == namespace.namespace,
                User.status == "active",
            )
            .limit(2)
        ).all()
        return rows[0] if len(rows) == 1 else None

    def current(self, digest: str, now: datetime) -> LoginSession | None:
        return self.session.scalar(
            select(LoginSession)
            .join(User, User.id == LoginSession.user_id)
            .join(ExternalIdentity, ExternalIdentity.id == LoginSession.identity_id)
            .where(
                LoginSession.token_digest == digest,
                LoginSession.revoked_at.is_(None),
                LoginSession.expires_at > now,
                User.status == "active",
                ExternalIdentity.user_id == LoginSession.user_id,
            )
        )

    def current_identity(
        self, digest: str, now: datetime, namespace: IdentityNamespace
    ) -> tuple[LoginSession, ExternalIdentity, LoginCredential | None, User] | None:
        """One current snapshot, including ambiguous namespace identity detection."""
        rows = self.session.execute(
            select(LoginSession, ExternalIdentity, LoginCredential, User)
            .join(User, User.id == LoginSession.user_id)
            .join(ExternalIdentity, ExternalIdentity.user_id == User.id)
            .outerjoin(LoginCredential, LoginCredential.user_id == User.id)
            .where(
                LoginSession.token_digest == digest,
                LoginSession.revoked_at.is_(None),
                LoginSession.expires_at > now,
                User.status == "active",
                ExternalIdentity.provider == namespace.provider,
                ExternalIdentity.namespace == namespace.namespace,
            )
            .limit(2)
            .execution_options(populate_existing=True)
        ).all()
        if len(rows) != 1:
            return None
        stored, identity, credential, user = rows[0]
        return stored, identity, credential, user

    def revoke_user(self, user_id: str, now: datetime, *, credential: bool = False) -> None:
        self.session.execute(
            update(LoginSession)
            .where(LoginSession.user_id == user_id, LoginSession.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        if credential:
            account = PasswordRepository(self.session).user_account(user_id)
            if account is not None:
                account.challenge_version += 1
            stored = self.user_credential(user_id)
            if stored is None:
                self.session.add(
                    LoginCredential(
                        user_id=user_id,
                        token_digest=secrets.token_hex(32),
                        generation=1,
                        issued_at=now,
                        disabled_at=now,
                    )
                )
            else:
                stored.disabled_at = now

    @staticmethod
    def _other_sessions(current: LoginSession, now: datetime) -> tuple[ColumnElement[bool], ...]:
        return (
            LoginSession.user_id == current.user_id,
            LoginSession.identity_id == current.identity_id,
            LoginSession.token_digest != current.token_digest,
            LoginSession.credential_digest == current.credential_digest,
            LoginSession.credential_generation.is_(None)
            if current.credential_generation is None
            else LoginSession.credential_generation == current.credential_generation,
            LoginSession.revoked_at.is_(None),
            LoginSession.expires_at > now,
        )

    def other_sessions(
        self, current: LoginSession, now: datetime
    ) -> list[tuple[datetime, datetime]]:
        return [
            (row.issued_at, row.expires_at)
            for row in self.session.execute(
                select(LoginSession.issued_at, LoginSession.expires_at)
                .where(*self._other_sessions(current, now))
                .order_by(LoginSession.issued_at.desc(), LoginSession.token_digest)
                .limit(21)
            )
        ]

    def revoke_other_sessions(self, current: LoginSession, now: datetime) -> int:
        result = self.session.execute(
            update(LoginSession)
            .where(*self._other_sessions(current, now))
            .values(revoked_at=now)
            .execution_options(synchronize_session=False)
        )
        assert isinstance(result, CursorResult)
        return result.rowcount
