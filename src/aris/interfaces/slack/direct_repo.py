"""Queries for this interface's private direct-message persistence only."""

from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from aris.interfaces.slack.direct_models import DirectConversation, DirectInput, DirectOutput


class DirectRepository:
    def __init__(self, session: Session, team: str) -> None:
        self.session, self.team = session, team

    def add(
        self,
        row: type[DirectConversation] | type[DirectInput] | type[DirectOutput],
        values: dict[str, Any],
    ) -> bool:
        insert = sqlite_insert if self.session.get_bind().dialect.name == "sqlite" else pg_insert
        return (
            self.session.scalar(
                insert(row).values(**values).on_conflict_do_nothing().returning(row.id)
            )
            is not None
        )

    def binding(self, identifier: str) -> DirectConversation | None:
        return self.session.scalar(
            select(DirectConversation)
            .where(DirectConversation.id == identifier, DirectConversation.team_id == self.team)
            .with_for_update()
        )

    def scope(self, user: str, channel: str, thread: str) -> DirectConversation | None:
        return self.session.scalar(
            select(DirectConversation)
            .where(
                DirectConversation.team_id == self.team,
                DirectConversation.user_id == user,
                DirectConversation.channel_id == channel,
                DirectConversation.thread_ts == thread,
            )
            .with_for_update()
        )

    def input(self, identifier: str, *, refresh: bool = False) -> DirectInput | None:
        # Explicit resets may finish waiting inputs. Reload under the binding lock;
        # never take an input-before-binding row lock.
        return self.session.scalar(
            select(DirectInput)
            .where(DirectInput.id == identifier, DirectInput.team_id == self.team)
            .execution_options(populate_existing=refresh)
        )

    def pending_output(self, binding: str) -> bool:
        return (
            self.session.scalar(
                select(DirectOutput.id)
                .join(DirectInput, DirectInput.id == DirectOutput.input_id)
                .where(
                    DirectInput.team_id == self.team,
                    DirectInput.binding_id == binding,
                    DirectOutput.state.in_(("ready", "sending")),
                )
                .limit(1)
            )
            is not None
        )

    def finish_waiting(self, binding: str) -> None:
        self.session.execute(
            update(DirectInput)
            .where(
                DirectInput.team_id == self.team,
                DirectInput.binding_id == binding,
                DirectInput.state == "waiting_model",
            )
            .values(state="finished")
        )

    def unfinished(self, binding: str) -> tuple[DirectInput, ...]:
        return tuple(
            self.session.scalars(
                select(DirectInput)
                .where(
                    DirectInput.team_id == self.team,
                    DirectInput.binding_id == binding,
                    DirectInput.state != "finished",
                )
                .order_by(DirectInput.created_at, DirectInput.id)
                .limit(33)
            )
        )

    def retire_unsent(self, input_id: str) -> None:
        self.session.execute(
            update(DirectOutput)
            .where(DirectOutput.input_id == input_id, DirectOutput.state == "ready")
            .values(state="failed", error_code="OWNER_STOPPED")
        )

    def received(self, external: str) -> DirectInput | None:
        return self.session.scalar(
            select(DirectInput).where(
                DirectInput.team_id == self.team, DirectInput.external_id == external
            )
        )

    def backlog(self, binding: str) -> int:
        return (
            self.session.scalar(
                select(func.count())
                .select_from(DirectInput)
                .where(DirectInput.binding_id == binding, DirectInput.state != "finished")
            )
            or 0
        )

    def working(self, binding: str) -> bool:
        return (
            self.session.scalar(
                select(DirectInput.id)
                .where(
                    DirectInput.binding_id == binding,
                    DirectInput.state.in_(("queued", "prepared")),
                )
                .limit(1)
            )
            is not None
        )

    def next_input(self) -> DirectInput | None:
        return self.session.scalar(
            select(DirectInput)
            .join(DirectConversation, DirectConversation.id == DirectInput.binding_id)
            .where(
                DirectInput.team_id == self.team,
                or_(
                    DirectInput.state.in_(("queued", "prepared")),
                    and_(
                        DirectInput.state == "waiting_model",
                        DirectConversation.connection_id.is_not(None),
                    ),
                ),
            )
            .order_by(DirectInput.created_at, DirectInput.id)
            .limit(1)
        )

    def recent_inputs(self, item: DirectInput) -> tuple[DirectInput, ...]:
        # Include controls and failed turns as hard context boundaries.
        return tuple(
            self.session.scalars(
                select(DirectInput)
                .where(
                    DirectInput.team_id == self.team,
                    DirectInput.binding_id == item.binding_id,
                )
                .order_by(DirectInput.created_at.desc(), DirectInput.id.desc())
                .limit(4)
            )
        )

    def earlier_waiting(self, item: DirectInput) -> bool:
        return (
            self.session.scalar(
                select(DirectInput.id)
                .where(
                    DirectInput.binding_id == item.binding_id,
                    DirectInput.state == "waiting_model",
                    DirectInput.created_at < item.created_at,
                )
                .limit(1)
            )
            is not None
        )

    def recover_outputs(self) -> int:
        ids = select(DirectInput.id).where(DirectInput.team_id == self.team)
        return len(
            self.session.scalars(
                update(DirectOutput)
                .where(DirectOutput.input_id.in_(ids), DirectOutput.state == "sending")
                .values(state="uncertain", error_code="INTERRUPTED_SEND")
                .returning(DirectOutput.id)
            ).all()
        )

    def next_output(self, now: datetime) -> DirectOutput | None:
        return self.session.scalar(
            select(DirectOutput)
            .join(DirectInput, DirectInput.id == DirectOutput.input_id)
            .where(
                DirectInput.team_id == self.team,
                DirectOutput.state == "ready",
                DirectOutput.available_at <= now,
            )
            .order_by(DirectOutput.available_at, DirectOutput.id)
            .limit(1)
            .with_for_update(of=DirectOutput)
        )

    def output(self, identifier: str) -> DirectOutput | None:
        return self.session.scalar(
            select(DirectOutput)
            .join(DirectInput, DirectInput.id == DirectOutput.input_id)
            .where(DirectInput.team_id == self.team, DirectOutput.id == identifier)
            .with_for_update(of=DirectOutput)
        )

    def input_output(self, input_id: str, kind: str) -> DirectOutput | None:
        return self.session.scalar(
            select(DirectOutput)
            .join(DirectInput, DirectInput.id == DirectOutput.input_id)
            .where(
                DirectInput.team_id == self.team,
                DirectOutput.input_id == input_id,
                DirectOutput.kind == kind,
            )
            .with_for_update(of=DirectOutput)
        )

    def retire_progress(self, input_id: str) -> None:
        row = self.input_output(input_id, "progress")
        if row is not None and row.state == "ready":
            row.state = "failed"
            row.error_code = row.error_code or "ANSWER_FINISHED"

    def next_output_at(self) -> datetime | None:
        return self.session.scalar(
            select(func.min(DirectOutput.available_at))
            .join(DirectInput, DirectInput.id == DirectOutput.input_id)
            .where(DirectInput.team_id == self.team, DirectOutput.state == "ready")
        )
