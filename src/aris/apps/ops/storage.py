import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aris.core.capacity import CapacityReport, compare_capacity, measure_capacity
from aris.core.config import Settings
from aris.core.db import build_engine, check_database, session_factory
from aris.core.storage import inspect_pending_events, inspect_storage
from aris.modules.lyra.ledger_entry_reuse_schemas import InspectLedgerEntryReuse
from aris.modules.lyra.ledger_entry_reuse_service import LedgerEntryReuseReader
from aris.modules.lyra.ledger_reuse_schemas import (
    InspectLedgerOperationReuse,
    LedgerReuseCursor,
)
from aris.modules.lyra.ledger_reuse_service import LedgerOperationReuseReader
from aris.modules.lyra.retention_origin_service import preview_pre_recording_retention
from aris.modules.lyra.retention_service import inspect_retention_dependencies
from aris.modules.vega.service import VegaService
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


def run() -> None:
    parser = argparse.ArgumentParser(description="Read-only capacity and retention preview")
    parser.add_argument(
        "--capacity-only",
        action="store_true",
        help="PostgreSQL table and index sizes only, without counting or scanning domain rows",
    )
    parser.add_argument(
        "--compare-to",
        type=Path,
        metavar="CAPACITY_JSON",
        help="Compare an earlier --capacity-only report from the same database and schema",
    )
    parser.add_argument("--older-than-days", type=int, help="Count old messages; never delete them")
    parser.add_argument(
        "--pending-types", action="store_true", help="Include bounded pending event-type counts"
    )
    parser.add_argument(
        "--retention-dependencies", action="store_true", help="Include Lyra source dependencies"
    )
    parser.add_argument(
        "--pre-recording-source",
        nargs=2,
        metavar=("AGENT", "NODE"),
        help="Inspect an early archive excluded by known recording origins; never delete",
    )
    parser.add_argument("--retention-before", type=datetime.fromisoformat)
    parser.add_argument("--retention-timezone", help="IANA timezone of the natural-week cutoff")
    parser.add_argument(
        "--ledger-operation-reuse",
        metavar="NODE",
        help="Verify a bounded page of original ledger receipt reuse; never delete",
    )
    parser.add_argument(
        "--ledger-operation-limit", type=int, help="Page size for receipt reuse (1–16)"
    )
    parser.add_argument(
        "--ledger-operation-after",
        nargs=2,
        metavar=("AS_OF", "DERIVATION_ID"),
        help="Continue the previous receipt reuse page",
    )
    parser.add_argument(
        "--ledger-entry-reuse",
        metavar="NODE",
        help="Verify bounded exact original measurement recovery; never delete",
    )
    parser.add_argument("--ledger-entry-limit", type=int, help="Entry recovery page size (1–16)")
    parser.add_argument(
        "--ledger-entry-after", type=int, help="Continue after the previous entry revision"
    )
    args = parser.parse_args()
    previous = None
    if args.capacity_only:
        if any(
            v is not None and v is not False
            for key, v in vars(args).items()
            if key not in {"capacity_only", "compare_to"}
        ):
            parser.error("--capacity-only cannot be combined with domain inspections")
        if args.compare_to is not None:
            if not args.compare_to.is_file():
                parser.error("expected a previous capacity report")
            with args.compare_to.open("rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                parser.error("capacity report exceeds 1 MiB")
            previous = CapacityReport.model_validate_json(raw).snapshot
    elif args.compare_to is not None:
        parser.error("--compare-to requires --capacity-only")
    if args.older_than_days is not None and args.older_than_days < 1:
        parser.error("--older-than-days must be positive")
    origin_args = (args.pre_recording_source, args.retention_before, args.retention_timezone)
    if args.ledger_operation_reuse is None and (
        args.ledger_operation_limit is not None or args.ledger_operation_after
    ):
        parser.error("ledger-operation paging requires --ledger-operation-reuse NODE")
    ledger_query = None
    entry_query = None
    if args.ledger_entry_reuse is None and (
        args.ledger_entry_limit is not None or args.ledger_entry_after is not None
    ):
        parser.error("ledger-entry paging requires --ledger-entry-reuse NODE")
    if args.ledger_entry_reuse is not None:
        if (
            args.ledger_operation_reuse is not None
            or args.older_than_days
            or args.pending_types
            or args.retention_dependencies
            or any(value is not None for value in origin_args)
        ):
            parser.error("ledger-entry inspection cannot be combined with other storage views")
        try:
            entry_query = InspectLedgerEntryReuse(
                node_id=args.ledger_entry_reuse,
                limit=args.ledger_entry_limit if args.ledger_entry_limit is not None else 16,
                after_revision=args.ledger_entry_after,
            )
        except (ValueError, TypeError):
            parser.error("entry reuse requires a node, limit 1–16 and a positive revision cursor")
    if args.ledger_operation_reuse is not None:
        if (
            args.older_than_days
            or args.pending_types
            or args.retention_dependencies
            or any(value is not None for value in origin_args)
        ):
            parser.error("ledger-operation inspection cannot be combined with other storage views")
        try:
            after = (
                LedgerReuseCursor.model_validate(
                    dict(zip(("as_of", "derivation_id"), args.ledger_operation_after, strict=True))
                )
                if args.ledger_operation_after
                else None
            )
            ledger_query = InspectLedgerOperationReuse(
                node_id=args.ledger_operation_reuse,
                limit=args.ledger_operation_limit
                if args.ledger_operation_limit is not None
                else 16,
                after=after,
            )
        except (ValueError, TypeError):
            parser.error("receipt reuse requires a node, limit 1–16 and an aware time/UUID cursor")
    if any(value is not None for value in origin_args) and not all(
        value is not None for value in origin_args
    ):
        parser.error("pre-recording inspection requires source, before and timezone")
    if args.pre_recording_source and (
        args.older_than_days or args.pending_types or args.retention_dependencies
    ):
        parser.error("pre-recording inspection cannot be combined with other storage views")
    settings = Settings()
    engine = build_engine(settings.database_url)
    try:
        check_database(engine)
        if args.capacity_only:
            snapshot = measure_capacity(engine)
            print(
                CapacityReport(
                    snapshot=snapshot,
                    comparison=compare_capacity(previous, snapshot) if previous else None,
                ).model_dump_json()
            )
            return
        if entry_query is not None:
            print(
                LedgerEntryReuseReader(session_factory(engine))
                .inspect(entry_query)
                .model_dump_json()
            )
            return
        if ledger_query is not None:
            print(
                LedgerOperationReuseReader(session_factory(engine))
                .inspect(ledger_query)
                .model_dump_json()
            )
            return
        if args.pre_recording_source:
            agent, node = args.pre_recording_source
            result = preview_pre_recording_retention(
                session_factory(engine),
                UsageArchiveHeadQuery(agent_id=agent, node_id=node),
                before=args.retention_before,
                timezone=args.retention_timezone,
            )
            print(result.model_dump_json())
            return
        cutoff = (
            datetime.now(UTC) - timedelta(days=args.older_than_days)
            if args.older_than_days is not None
            else None
        )
        sessions = session_factory(engine)
        observations = VegaService(sessions, settings).storage(cutoff)
        report = {
            "read_only": True,
            "storage": inspect_storage(engine).model_dump(mode="json"),
            "observations": observations.model_dump(mode="json"),
        }
        if args.pending_types:
            report["pending_events"] = inspect_pending_events(engine).model_dump(mode="json")
        if args.retention_dependencies:
            report["retention_dependencies"] = inspect_retention_dependencies(sessions).model_dump(
                mode="json"
            )
        print(json.dumps(report))
    finally:
        engine.dispose()


def main() -> None:
    try:
        run()
    except Exception as exc:
        print(json.dumps({"error_type": type(exc).__name__, "read_only": True}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
