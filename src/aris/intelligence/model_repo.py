"""Private model queries; the owning service supplies current identity and transactions."""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, and_, case, cast, func, or_, select, type_coerce, update
from sqlalchemy.orm import Session, load_only
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from aris.core.access.admin_schemas import IdentityNamespace
from aris.intelligence.conversation_purpose import ConversationPurpose
from aris.intelligence.model_records import (
    ModelConnectionRow,
    ModelConversationRow,
    ModelInvocationRow,
    ModelRunRow,
)
from aris.intelligence.model_usage import ModelUsageGroup, ModelUsageTotals
from aris.intelligence.role_dialogue import RoleInvocationUsage


class ModelRepository:
    def __init__(self, session: Session, namespace: IdentityNamespace) -> None:
        self.session, self.namespace = session, namespace

    def _namespace(
        self, model: type[ModelConnectionRow] | type[ModelRunRow] | type[ModelConversationRow]
    ) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
        return (
            model.identity_provider == self.namespace.provider,
            model.identity_namespace == self.namespace.namespace,
        )

    def connections(self, owner: UUID, *, admin: bool) -> tuple[ModelConnectionRow, ...]:
        query = select(ModelConnectionRow).where(*self._namespace(ModelConnectionRow))
        if not admin:
            query = query.where(
                or_(
                    ModelConnectionRow.owner_id == str(owner),
                    ModelConnectionRow.shared & ModelConnectionRow.enabled,
                )
            )
        return tuple(
            self.session.scalars(
                query.order_by(ModelConnectionRow.created_at, ModelConnectionRow.id).limit(32)
            )
        )

    def connection(self, identifier: UUID, *, lock: bool = False) -> ModelConnectionRow | None:
        query = select(ModelConnectionRow).where(
            ModelConnectionRow.id == str(identifier), *self._namespace(ModelConnectionRow)
        )
        return self.session.scalar(query.with_for_update() if lock else query)

    def request(self, owner: UUID, client_id: UUID) -> ModelRunRow | None:
        return self.session.scalar(
            select(ModelRunRow).where(
                ModelRunRow.owner_id == str(owner),
                ModelRunRow.client_request_id == str(client_id),
                *self._namespace(ModelRunRow),
            )
        )

    def run(self, owner: UUID, identifier: UUID, *, lock: bool = False) -> ModelRunRow | None:
        query = select(ModelRunRow).where(
            ModelRunRow.id == str(identifier),
            ModelRunRow.owner_id == str(owner),
            *self._namespace(ModelRunRow),
        )
        return self.session.scalar(query.with_for_update() if lock else query)

    def history(self, owner: UUID, *, legacy_only: bool = False) -> tuple[ModelRunRow, ...]:
        query = (
            select(ModelRunRow)
            .where(ModelRunRow.owner_id == str(owner), *self._namespace(ModelRunRow))
            .options(
                load_only(
                    ModelRunRow.id, ModelRunRow.prompt, ModelRunRow.state, ModelRunRow.created_at
                )
            )
        )
        if legacy_only:
            query = query.where(ModelRunRow.conversation_id.is_(None))
        return tuple(
            self.session.scalars(
                query.order_by(ModelRunRow.created_at.desc(), ModelRunRow.id.desc()).limit(20)
            )
        )

    def active_run(self, owner: UUID) -> ModelRunRow | None:
        return self.session.scalar(
            select(ModelRunRow)
            .where(
                ModelRunRow.owner_id == str(owner),
                *self._namespace(ModelRunRow),
                ModelRunRow.state.in_(("pending", "running")),
            )
            .limit(1)
        )

    def conversations(
        self,
        owner: UUID,
        before: datetime | None = None,
        before_id: UUID | None = None,
        *,
        search: str = "",
        include_prompts: bool = False,
        purpose: ConversationPurpose | None = None,
        updated_from: datetime | None = None,
        updated_until: datetime | None = None,
    ) -> tuple[ModelConversationRow, ...]:
        row = ModelConversationRow
        query = select(row).where(row.owner_id == str(owner), *self._namespace(row))
        if updated_from is not None and updated_until is not None:
            query = query.where(row.updated_at >= updated_from, row.updated_at < updated_until)
        if purpose is not None:
            first = ModelRunRow
            details = (
                cast(first.result_details, JSON)
                if self.session.get_bind().dialect.name == "postgresql"
                else type_coerce(first.result_details, JSON)
            )
            query = query.join(
                first,
                and_(
                    first.conversation_id == row.id,
                    first.turn_index == 1,
                    first.owner_id == str(owner),
                    *self._namespace(first),
                ),
            ).where(func.coalesce(details["purpose"].as_string(), "resources") == purpose)
        if search:
            term = search.lower()
            matches = func.lower(row.title).contains(term, autoescape=True)
            if include_prompts:
                turn = ModelRunRow
                # Only correlate the thread, even when the purpose filter joins turn one.
                asked = (
                    select(1)
                    .select_from(turn)
                    .where(
                        turn.conversation_id == row.id,
                        turn.owner_id == str(owner),
                        *self._namespace(turn),
                        func.lower(turn.prompt).contains(term, autoescape=True),
                    )
                    .correlate(row)
                    .exists()
                )
                matches = or_(matches, asked)
            query = query.where(matches)
        if before is not None and before_id is not None:
            query = query.where(
                or_(
                    row.updated_at < before, and_(row.updated_at == before, row.id < str(before_id))
                )
            )
        return tuple(
            self.session.scalars(query.order_by(row.updated_at.desc(), row.id.desc()).limit(21))
        )

    def conversation(
        self, owner: UUID, identifier: UUID, *, lock: bool = False
    ) -> ModelConversationRow | None:
        row = ModelConversationRow
        query = select(row).where(
            row.id == str(identifier), row.owner_id == str(owner), *self._namespace(row)
        )
        return self.session.scalar(
            query.with_for_update().execution_options(populate_existing=True) if lock else query
        )

    def advance_conversation(self, row: ModelConversationRow, expected: int, now: datetime) -> bool:
        changed = self.session.execute(
            update(ModelConversationRow)
            .where(
                ModelConversationRow.id == row.id,
                ModelConversationRow.version == expected,
                ModelConversationRow.closed_at.is_(None),
            )
            .values(version=expected + 1, updated_at=now)
            .returning(ModelConversationRow.id)
        )
        return changed.scalar_one_or_none() is not None

    def conversation_runs(
        self, owner: UUID, identifier: UUID, before: int | None = None
    ) -> tuple[ModelRunRow, ...]:
        row = ModelRunRow
        query = select(row).where(
            row.conversation_id == str(identifier),
            row.owner_id == str(owner),
            *self._namespace(row),
        )
        if before is not None:
            query = query.where(row.turn_index < before)
        return tuple(self.session.scalars(query.order_by(row.turn_index.desc()).limit(5)))

    def completed_count(self, owner: UUID, identifier: UUID, turn: int) -> int:
        row = ModelRunRow
        return (
            self.session.scalar(
                select(func.count())
                .select_from(row)
                .where(
                    row.conversation_id == str(identifier),
                    row.owner_id == str(owner),
                    row.turn_index < turn,
                    row.state == "completed",
                    row.answer != "",
                    *self._namespace(row),
                )
            )
            or 0
        )

    def completed_turn(self, owner: UUID, identifier: UUID, turn: int) -> bool:
        row = ModelRunRow
        return (
            self.session.scalar(
                select(row.id).where(
                    row.conversation_id == str(identifier),
                    row.owner_id == str(owner),
                    row.turn_index == turn,
                    row.state == "completed",
                    row.answer != "",
                    *self._namespace(row),
                )
            )
            is not None
        )

    def completed_context(
        self, owner: UUID, identifier: UUID, turn: int
    ) -> tuple[tuple[ModelRunRow, ...], int]:
        row = ModelRunRow
        conditions = (
            row.conversation_id == str(identifier),
            row.owner_id == str(owner),
            row.turn_index < turn,
            row.state == "completed",
            row.answer != "",
            *self._namespace(row),
        )
        rows = tuple(
            self.session.scalars(
                select(row)
                .options(load_only(row.id, row.prompt, row.answer, row.turn_index))
                .where(*conditions)
                .order_by(row.turn_index.desc())
                .limit(16)
            )
        )
        return rows, self.completed_count(owner, identifier, turn)

    def details_at_turn(self, owner: UUID, identifier: UUID, turn: int) -> str | None:
        row = ModelRunRow
        return self.session.scalar(
            select(row.result_details).where(
                row.owner_id == str(owner),
                *self._namespace(row),
                row.conversation_id == str(identifier),
                row.turn_index == turn,
            )
        )

    def conversation_details(self, owner: UUID, identifier: UUID) -> str | None:
        return self.details_at_turn(owner, identifier, 1)

    def invocation(self, identifier: UUID) -> ModelInvocationRow | None:
        return self.session.scalar(
            select(ModelInvocationRow)
            .join(ModelRunRow, ModelInvocationRow.run_id == ModelRunRow.id)
            .where(ModelInvocationRow.id == str(identifier), *self._namespace(ModelRunRow))
            .with_for_update()
        )

    def _usage_query(
        self, owner: UUID | None, start: datetime | None, end: datetime | None
    ) -> Select[Any]:
        row = ModelInvocationRow
        query = (
            select(
                func.count(row.id).label("attempts"),
                func.sum(case((row.state.in_(("completed", "tool_calls")), 1), else_=0)).label(
                    "completed"
                ),
                func.sum(
                    case((row.state.in_(("failed", "incomplete", "refused")), 1), else_=0)
                ).label("failed"),
                func.sum(case((row.state == "interrupted", 1), else_=0)).label("interrupted"),
                func.sum(case((row.state == "started", 1), else_=0)).label("in_progress"),
                func.sum(row.input_tokens).label("input_tokens"),
                func.sum(row.output_tokens).label("output_tokens"),
                func.sum(case((row.input_tokens.is_(None), 1), else_=0)).label("missing_input"),
                func.sum(case((row.output_tokens.is_(None), 1), else_=0)).label("missing_output"),
                func.sum(case((row.cost_usd.is_(None), 1), else_=0)).label("missing_cost"),
                func.sum(row.cost_usd).label("cost"),
            )
            .join(ModelRunRow, row.run_id == ModelRunRow.id)
            .where(*self._namespace(ModelRunRow))
        )
        if start is not None:
            query = query.where(row.started_at >= start)
        if end is not None:
            query = query.where(row.started_at < end)
        if owner is not None:
            query = query.where(row.owner_id == str(owner))
        return query

    def conversation_usage(
        self, owner: UUID, identifier: UUID
    ) -> tuple[int, ModelUsageTotals, int]:
        runs = ModelRunRow
        questions = (
            select(func.count(runs.id))
            .where(
                runs.owner_id == str(owner),
                runs.conversation_id == str(identifier),
                *self._namespace(runs),
            )
            .correlate(None)
            .scalar_subquery()
        )
        row = self.session.execute(
            self._usage_query(owner, None, None)
            .where(runs.owner_id == str(owner), runs.conversation_id == str(identifier))
            .add_columns(questions.label("questions"))
        ).one()
        totals, in_progress = self._usage_totals(row)
        return row.questions, totals, in_progress

    def invocation_count(self, owner: UUID, run_id: UUID) -> int:
        return (
            self.session.scalar(
                select(func.count(ModelInvocationRow.id)).where(
                    ModelInvocationRow.owner_id == str(owner),
                    ModelInvocationRow.run_id == str(run_id),
                )
            )
            or 0
        )

    def role_invocation_usage(self, owner: UUID, run_id: UUID) -> tuple[RoleInvocationUsage, ...]:
        row = ModelInvocationRow
        groups = self.session.execute(
            self._usage_query(owner, None, None)
            .where(ModelRunRow.owner_id == str(owner), ModelRunRow.id == str(run_id))
            .add_columns(
                row.role_id,
                func.min(row.ordinal).label("first_ordinal"),
                func.max(row.ordinal).label("last_ordinal"),
            )
            .group_by(row.role_id)
            .order_by(row.role_id)
            .limit(3)
        ).all()
        result = []
        for group in groups:
            totals, active = self._usage_totals(group)
            result.append(
                RoleInvocationUsage(
                    role=group.role_id,
                    totals=totals,
                    in_progress=active,
                    first_ordinal=group.first_ordinal,
                    last_ordinal=group.last_ordinal,
                )
            )
        return tuple(result)

    @staticmethod
    def _usage_totals(result: Any) -> tuple[ModelUsageTotals, int]:
        return ModelUsageTotals(
            attempts=result.attempts,
            completed=result.completed or 0,
            failed=result.failed or 0,
            interrupted=result.interrupted or 0,
            known_input_tokens=result.input_tokens or 0,
            known_output_tokens=result.output_tokens or 0,
            missing_input_reports=result.missing_input or 0,
            missing_output_reports=result.missing_output or 0,
            known_cost_usd=result.cost or Decimal(0),
            missing_cost_reports=result.missing_cost or 0,
            cost_basis=(
                "configured_estimate" if result.attempts > (result.missing_cost or 0) else None
            ),
        ), result.in_progress or 0

    def usage(
        self, owner: UUID | None, start: datetime, end: datetime
    ) -> tuple[ModelUsageTotals, int, tuple[ModelUsageGroup, ...], bool]:
        row = ModelInvocationRow
        grouped = (
            self._usage_query(owner, start, end)
            .add_columns(row.protocol, row.model)
            .group_by(row.protocol, row.model)
            .subquery()
        )
        metrics = (
            "attempts",
            "completed",
            "failed",
            "interrupted",
            "in_progress",
            "input_tokens",
            "output_tokens",
            "missing_input",
            "missing_output",
            "missing_cost",
            "cost",
        )
        # Window totals include every model even when only the first 128 groups are displayed.
        # One statement gives the totals and groups the same observation boundary.
        query = (
            select(
                grouped,
                *(func.sum(grouped.c[name]).over().label("total_" + name) for name in metrics),
            )
            .order_by(grouped.c.attempts.desc(), grouped.c.protocol, grouped.c.model)
            .limit(129)
        )
        results = self.session.execute(query).all()
        if not results:
            return ModelUsageTotals(), 0, (), False
        summary = SimpleNamespace(
            **{name: results[0]._mapping["total_" + name] for name in metrics}
        )
        totals, in_progress = self._usage_totals(summary)
        groups = []
        for result in results[:128]:
            part, active = self._usage_totals(result)
            groups.append(
                ModelUsageGroup(
                    protocol=result.protocol, model=result.model, totals=part, in_progress=active
                )
            )
        return totals, in_progress, tuple(groups), len(results) > 128

    def workspace_period_usage(
        self, start: datetime, end: datetime
    ) -> tuple[ModelUsageTotals, int]:
        return self._usage_totals(self.session.execute(self._usage_query(None, start, end)).one())

    def interrupt_previous_runs(self, host_id: str, now: datetime) -> int:
        host_runs = select(ModelRunRow.id).where(
            *self._namespace(ModelRunRow),
            ModelRunRow.host_id == host_id,
        )
        self.session.execute(
            update(ModelInvocationRow)
            .where(ModelInvocationRow.run_id.in_(host_runs), ModelInvocationRow.state == "started")
            .values(state="interrupted", finished_at=now, error_code="process_restarted")
        )
        result = self.session.scalars(
            update(ModelRunRow)
            .where(ModelRunRow.id.in_(host_runs), ModelRunRow.state.in_(("pending", "running")))
            .values(state="interrupted", finished_at=now, error_code="process_restarted")
            .returning(ModelRunRow.id)
        )
        return len(result.all())
