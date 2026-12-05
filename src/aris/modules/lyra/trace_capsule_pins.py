"""Indexed original source ranges of retained reconstruction dependencies."""

from typing import Any

from sqlalchemy import BigInteger, case, cast, func, literal_column, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.models import UsageDerivation


# SQL is kept identical to the migration's expression indexes, including fixed
# JSON path literals; prepared plans must not lose the reverse lookup index.
def original_derivation_bound(db: Session, *, last: bool = False) -> Any:
    d = UsageDerivation
    if db.get_bind().dialect.name == "postgresql":
        value = case(
            (
                d.input_in_result,
                cast(d.canonical_result, JSONB).op("->")(literal_column("'request'")),
            ),
            else_=cast(d.canonical_request, JSONB),
        )
        return cast(
            value.op("->")(literal_column("'sources'"))
            .op("->")(literal_column("-1" if last else "0"))
            .op("->>")(literal_column("'expected_seq'")),
            BigInteger,
        )
    original = case(
        (d.input_in_result, func.json_extract(d.canonical_result, "$.request")),
        else_=d.canonical_request,
    )
    return cast(
        func.json_extract(
            original, "$.sources[#-1].expected_seq" if last else "$.sources[0].expected_seq"
        ),
        BigInteger,
    )


def retired_derivation_bound(db: Session, *, last: bool = False) -> Any:
    raw = DerivationRetirementRow.canonical_receipt
    field = "last_seq" if last else "first_seq"
    if db.get_bind().dialect.name == "postgresql":
        return cast(
            cast(raw, JSONB).op("#>>")(literal_column("'{provenance," + field + "}'")),
            BigInteger,
        )
    return cast(func.json_extract(raw, "$.provenance." + field), BigInteger)


def retained_derivation_source_queries(
    db: Session, *, agent_id: str, node_id: str, first_seq: int, last_seq: int
) -> tuple[Any, Any, Any]:
    d, r = UsageDerivation, DerivationRetirementRow
    first, last = original_derivation_bound(db), original_derivation_bound(db, last=True)
    original = (
        select(d.id)
        .where(
            d.agent_id == agent_id,
            d.node_id == node_id,
            ~select(r.derivation_id).where(r.derivation_id == d.id).exists(),
            first <= last_seq,
            last >= first_seq,
        )
        .limit(1)
    )
    retired = (
        select(r.derivation_id)
        .where(
            r.node_id == node_id,
            or_(
                retired_derivation_bound(db).is_(None),
                retired_derivation_bound(db, last=True).is_(None),
                retired_derivation_bound(db) < 1,
                retired_derivation_bound(db, last=True) < retired_derivation_bound(db),
                (retired_derivation_bound(db) <= last_seq)
                & (retired_derivation_bound(db, last=True) >= first_seq),
            ),
        )
        .limit(1)
    )
    # A malformed/missing original source range is unknown, never permission to
    # discard its possible source. Keep this predicate equal to the partial
    # index, including literal 1, so generic prepared plans can use it too.
    unknown = (
        select(d.id)
        .where(
            d.agent_id == agent_id,
            d.node_id == node_id,
            ~select(r.derivation_id).where(r.derivation_id == d.id).exists(),
            or_(first.is_(None), last.is_(None), first < literal_column("1"), last < first),
        )
        .limit(1)
    )
    return unknown, original, retired


def retained_derivation_source_pin(
    db: Session, *, agent_id: str, node_id: str, first_seq: int, last_seq: int
) -> bool:
    return any(
        db.scalar(query) is not None
        for query in retained_derivation_source_queries(
            db, agent_id=agent_id, node_id=node_id, first_seq=first_seq, last_seq=last_seq
        )
    )
