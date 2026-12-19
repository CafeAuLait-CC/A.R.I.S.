"""Operator diagnostics over retained reporting timestamps, independent of usage facts."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from heapq import nlargest
from itertools import pairwise
from typing import Literal, Self

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import Contract, DomainError
from aris.modules.vega.repo import VegaRepository

MAX_OBSERVATIONS = 32768


class ArrivalWindow(Contract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    start_at: AwareDatetime
    end_at: AwareDatetime
    threshold_seconds: int = Field(strict=True, ge=1, le=86400)

    @model_validator(mode="after")
    def bounded(self) -> Self:
        span = self.end_at.astimezone(UTC) - self.start_at.astimezone(UTC)
        if not timedelta() < span <= timedelta(hours=26):
            raise ValueError("Choose an interval up to 26 hours")
        return self


class ReportGap(Contract):
    previous_at: AwareDatetime
    next_at: AwareDatetime
    spacing_ms: float


class SpacingStats(Contract):
    internal_intervals: int
    over_threshold: int
    excess_ms: float | None
    longest_over_threshold: tuple[ReportGap, ...]


class ArrivalStats(Contract):
    retained_messages: int
    negative_clock_deltas: int
    max_apparent_clock_lead_ms: float | None
    nonnegative_samples: int
    within_threshold: int
    over_threshold: int
    received_after_window: int
    p50_ms: float | None
    p95_ms: float | None
    max_ms: float | None
    first_observed_at: AwareDatetime | None
    last_observed_at: AwareDatetime | None
    largest_observation_spacing_ms: float | None
    observation_spacing: SpacingStats
    in_window_receipt_spacing: SpacingStats


class ArrivalReport(Contract):
    window: ArrivalWindow
    read_at: AwareDatetime
    telemetry: ArrivalStats
    heartbeat: ArrivalStats
    other_messages: int
    basis: Literal["retained_envelope_times"] = "retained_envelope_times"
    availability: Literal["not_assessed"] = "not_assessed"
    payload_freshness: Literal["not_assessed"] = "not_assessed"


def _ms(span: timedelta) -> float:
    return span // timedelta(microseconds=1) / 1000


def _spacing(times: list[datetime], limit: timedelta) -> SpacingStats:
    """Compare adjacent retained timestamps only, without inventing window edges."""
    gaps = [(b - a, a, b) for a, b in pairwise(times) if b - a > limit]
    excess = sum((span - limit for span, _, _ in gaps), timedelta())
    return SpacingStats(
        internal_intervals=max(0, len(times) - 1),
        over_threshold=len(gaps),
        excess_ms=_ms(excess) if len(times) > 1 else None,
        longest_over_threshold=tuple(
            ReportGap(previous_at=a, next_at=b, spacing_ms=_ms(span))
            for span, a, b in nlargest(5, gaps, key=lambda item: item[0])
        ),
    )


def _stats(window: ArrivalWindow, pairs: list[tuple[datetime, datetime]]) -> ArrivalStats:
    observations = sorted(obs for obs, _ in pairs)
    receipts = sorted(
        received for _, received in pairs if window.start_at <= received < window.end_at
    )
    deltas = sorted(received - obs for obs, received in pairs if received >= obs)
    limit = timedelta(seconds=window.threshold_seconds)
    within = sum(delta <= limit for delta in deltas)
    return ArrivalStats(
        retained_messages=len(pairs),
        negative_clock_deltas=len(pairs) - len(deltas),
        max_apparent_clock_lead_ms=max(
            (_ms(obs - received) for obs, received in pairs if obs > received), default=None
        ),
        nonnegative_samples=len(deltas),
        within_threshold=within,
        over_threshold=len(deltas) - within,
        received_after_window=sum(received >= window.end_at for _, received in pairs),
        p50_ms=_ms(deltas[(len(deltas) - 1) // 2]) if deltas else None,
        p95_ms=_ms(deltas[(95 * len(deltas) - 1) // 100]) if deltas else None,
        max_ms=_ms(deltas[-1]) if deltas else None,
        first_observed_at=observations[0] if observations else None,
        last_observed_at=observations[-1] if observations else None,
        largest_observation_spacing_ms=max(
            (_ms(b - a) for a, b in pairwise(observations)), default=None
        ),
        observation_spacing=_spacing(observations, limit),
        in_window_receipt_spacing=_spacing(receipts, limit),
    )


class ArrivalReader:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ):
        self.sessions = sessions
        self.clock = clock or (lambda: datetime.now(UTC))

    def read(self, window: ArrivalWindow) -> ArrivalReport:
        query = ArrivalWindow.model_validate(window.model_dump())
        now = self.clock()
        if now.tzinfo is None or query.end_at.astimezone(UTC) > now.astimezone(UTC):
            raise ValueError("End time must have elapsed")
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                elif db.get_bind().dialect.name == "sqlite":
                    db.execute(text("BEGIN"))
                transaction_budget(db, 100, 2500, 5000)
                rows = VegaRepository(db).arrival_metadata(
                    query.node_id,
                    query.start_at.astimezone(UTC),
                    query.end_at.astimezone(UTC),
                    MAX_OBSERVATIONS + 1,
                )
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Reporting timestamps unavailable", 503
            ) from None
        if len(rows) > MAX_OBSERVATIONS:
            raise DomainError(
                "VALIDATION_ERROR", "Too many reports. Choose a shorter interval", 422
            )
        telemetry = [(obs, received) for kind, obs, received in rows if kind == "telemetry"]
        heartbeats = [(obs, received) for kind, obs, received in rows if kind == "heartbeat"]
        return ArrivalReport(
            window=query,
            read_at=now,
            telemetry=_stats(query, telemetry),
            heartbeat=_stats(query, heartbeats),
            other_messages=len(rows) - len(telemetry) - len(heartbeats),
        )
