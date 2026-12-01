"""Evaluate daily recorded use inside the model service's identity-owned transaction."""

from datetime import datetime

from sqlalchemy.orm import Session

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.intelligence.model_repo import ModelRepository
from aris.intelligence.model_usage import ModelBudget, ModelUsageTotals
from aris.intelligence.workspace_budget_repo import WorkspaceBudgetRepository
from aris.intelligence.workspace_budget_schemas import (
    WorkspaceDailyBudgetView,
    daily_budget_period,
    daily_budget_state,
)

BUDGET_MESSAGES = {
    "token_limit": "工作区今日 Token 已达到阈值，请下一自然日再试或联系管理员。",
    "cost_limit": "工作区今日估算费用已达到阈值，请下一自然日再试或联系管理员。",
    "usage_unverified": "今日部分 Token 用量缺报，暂时无法核对预算，请联系管理员。",
    "cost_unverified": "今日部分费用未知，暂时无法核对费用预算，请联系管理员。",
}


def daily_budget_error_text(code: str | None) -> str | None:
    if code is None or not code.startswith("MODEL_DAILY_"):
        return None
    return BUDGET_MESSAGES.get(code.removeprefix("MODEL_DAILY_").lower())


def daily_budget_summary(db: Session, namespace: IdentityNamespace) -> ModelBudget:
    row, settings = WorkspaceBudgetRepository(db, namespace).get()
    return ModelBudget(**settings.model_dump()) if row else ModelBudget()


def daily_budget_view(
    db: Session, namespace: IdentityNamespace, now: datetime, *, admin: bool
) -> WorkspaceDailyBudgetView:
    row, settings = WorkspaceBudgetRepository(db, namespace).get()
    start, end = daily_budget_period(now, settings.timezone)
    totals, in_progress = (
        ModelRepository(db, namespace).workspace_period_usage(start, end)
        if admin or not settings.unlimited
        else (ModelUsageTotals(), 0)
    )
    state = daily_budget_state(settings, totals, in_progress)
    return WorkspaceDailyBudgetView(
        version=row.version if row else 0,
        settings=settings,
        state=state,
        can_start=state in {"unlimited", "available"},
        can_manage=admin,
        start_at=start,
        end_at=end,
        read_at=now,
        updated_at=utc(row.updated_at) if row else None,
        totals=totals if admin else None,
        in_progress=in_progress if admin else None,
    )


def require_daily_budget(db: Session, namespace: IdentityNamespace, now: datetime) -> None:
    WorkspaceBudgetRepository(db, namespace).lock()
    view = daily_budget_view(db, namespace, now, admin=False)
    if not view.can_start:
        raise DomainError("MODEL_DAILY_" + view.state.upper(), BUDGET_MESSAGES[view.state], 429)
