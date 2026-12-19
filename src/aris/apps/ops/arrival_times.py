"""Inspect Vega arrival delays and internal gaps among retained reports, without message bodies."""

import argparse
from datetime import datetime

from sqlalchemy.exc import SQLAlchemyError

from aris.core.config import Settings
from aris.core.contracts import DomainError
from aris.core.db import build_engine, check_database, session_factory
from aris.modules.vega.arrival_service import ArrivalReader, ArrivalWindow


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("node")
    parser.add_argument("--since", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument(
        "--threshold-seconds",
        type=int,
        required=True,
        help="Compare both arrival delay and adjacent spacing against this limit. "
        "Receipt spacing excludes receipts outside the observation window. "
        "Neither spacing nor excess duration measures downtime.",
    )
    args = parser.parse_args(argv)
    try:
        query = ArrivalWindow(
            node_id=args.node,
            start_at=datetime.fromisoformat(args.since),
            end_at=datetime.fromisoformat(args.until),
            threshold_seconds=args.threshold_seconds,
        )
        engine = build_engine(Settings().database_url)
        try:
            check_database(engine)
            report = ArrivalReader(session_factory(engine)).read(query)
        finally:
            engine.dispose()
    except DomainError as error:
        parser.error(error.message)
    except (ValueError, OverflowError, SQLAlchemyError):
        parser.error(
            "Check database settings and provide a completed, offset-aware interval up to 26 hours"
        )
    print(report.model_dump_json())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
