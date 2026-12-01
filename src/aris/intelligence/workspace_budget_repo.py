"""Private namespace settings queries, sharing short admission and editing locks."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import text, update
from sqlalchemy.orm import Session

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.contracts import DomainError
from aris.intelligence.model_records import ModelWorkspaceBudgetRow
from aris.intelligence.workspace_budget_schemas import (
    SaveWorkspaceDailyBudget,
    WorkspaceDailyBudget,
)


class WorkspaceBudgetRepository:
    def __init__(self, db: Session, namespace: IdentityNamespace) -> None:
        self.db, self.namespace = db, namespace

    def lock(self) -> None:
        if self.db.get_bind().dialect.name == "postgresql":
            self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": "model-budget:" + self.namespace.model_dump_json()},
            )

    def get(self) -> tuple[ModelWorkspaceBudgetRow | None, WorkspaceDailyBudget]:
        row = self.db.get(
            ModelWorkspaceBudgetRow, (self.namespace.provider, self.namespace.namespace)
        )
        if row is None:
            return None, WorkspaceDailyBudget()
        try:
            if len(row.settings.encode()) > 1024:
                raise ValueError("Budget settings exceed the read budget")
            settings = WorkspaceDailyBudget.model_validate_json(row.settings)
            if settings.model_dump_json() != row.settings:
                raise ValueError("Budget settings are not canonical")
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "MODEL_BUDGET_UNAVAILABLE", "Daily model budget is unavailable", 503
            ) from None
        return row, settings

    def save(self, request: SaveWorkspaceDailyBudget, owner: UUID, now: datetime) -> None:
        row, _ = self.get()
        if request.expected_version != (row.version if row else 0):
            raise DomainError("CONFLICT", "Daily model budget changed; reload it", 409)
        if row is None:
            self.db.add(
                ModelWorkspaceBudgetRow(
                    identity_provider=self.namespace.provider,
                    identity_namespace=self.namespace.namespace,
                    version=1,
                    settings=request.settings.model_dump_json(),
                    updated_by=str(owner),
                    updated_at=now,
                )
            )
            self.db.flush()
            return
        changed = self.db.execute(
            update(ModelWorkspaceBudgetRow)
            .where(
                ModelWorkspaceBudgetRow.identity_provider == self.namespace.provider,
                ModelWorkspaceBudgetRow.identity_namespace == self.namespace.namespace,
                ModelWorkspaceBudgetRow.version == request.expected_version,
            )
            .values(
                version=request.expected_version + 1,
                settings=request.settings.model_dump_json(),
                updated_by=str(owner),
                updated_at=now,
            )
            .returning(ModelWorkspaceBudgetRow.version)
        )
        if changed.scalar_one_or_none() is None:
            raise DomainError("CONFLICT", "Daily model budget changed; reload it", 409)
