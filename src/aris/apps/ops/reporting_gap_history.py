"""Inspect or capture a bounded set of observed reporting gaps."""

import argparse
import json
import signal
import sys
from pathlib import Path
from time import monotonic, sleep
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, SecretStr, model_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from aris.apps.composition.reporting_notices import (
    ReportingNoticeConfig,
    ReportingNoticeRunner,
    build_reporting_notice_runner,
)
from aris.apps.ops.identity import read_private
from aris.apps.ops.identity_ui import LocalSlackSettings
from aris.core.access.schemas import AccessContract
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db import build_engine, check_database, session_factory
from aris.modules.lyra.activity_preview import MAX_PREVIEW_MESSAGES
from aris.modules.lyra.activity_preview_service import ActivityPreviewService
from aris.modules.lyra.reporting_gap_history_schemas import MAX_SAVED_GAPS
from aris.modules.lyra.reporting_gap_history_service import ReportingGapHistoryService
from aris.modules.lyra.sampling_history_service import SamplingHistoryService
from aris.modules.vega.gpu_hardware_service import VegaGpuHardwareObservations
from aris.modules.vega.usage_archive_schemas import MAX_ARCHIVE_SEQ, UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive


class GapHistoryDatabaseConfig(AccessContract):
    environment: Literal["development", "test"] = "development"
    database_url: SecretStr = Field(min_length=1, repr=False)
    actor_id: UUID


class GapHistoryConfig(GapHistoryDatabaseConfig):
    source: UsageArchiveHeadQuery


class ReportingScanBinding(AccessContract):
    source: UsageArchiveHeadQuery
    first_seq: int = Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True)


class GapHistoryWorkerConfig(GapHistoryDatabaseConfig):
    enabled: bool = Field(default=False, strict=True)
    sources: tuple[ReportingScanBinding, ...] = Field(min_length=1, max_length=8)
    poll_seconds: int = Field(default=60, ge=1, le=300, strict=True)
    sampling_sources: tuple[ReportingScanBinding, ...] = Field(default=(), max_length=8)
    track_gpu_presence: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    detect_report_silence: bool = Field(default=False, strict=True)
    notice_config: Path | None = None

    @model_validator(mode="after")
    def distinct_nodes(self) -> "GapHistoryWorkerConfig":
        if self.notice_config is not None and not self.detect_report_silence:
            raise ValueError("Reception notices require explicit silence detection")
        if self.track_gpu_presence and not self.sampling_sources:
            raise ValueError("GPU presence history requires explicit GPU sampling sources")
        if len({binding.source.node_id for binding in self.sources}) != len(self.sources):
            raise ValueError("Choose one reporting source for each node")
        if len({binding.source.node_id for binding in self.sampling_sources}) != len(
            self.sampling_sources
        ) or any(
            binding.source not in tuple(item.source for item in self.sources)
            for binding in self.sampling_sources
        ):
            raise ValueError("GPU health sources must be distinct configured reporting nodes")
        return self


def _run_scans(
    history: ReportingGapHistoryService,
    actor: ActorContext,
    config: GapHistoryWorkerConfig,
    maximum: int,
    sampling: SamplingHistoryService | None = None,
    notices: ReportingNoticeRunner | None = None,
) -> None:
    stop_requested = False

    def stop(_signal: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    for requested in (signal.SIGINT, signal.SIGTERM):
        signal.signal(requested, stop)
    next_scan = dict.fromkeys((binding.source.node_id for binding in config.sources), 0.0)
    previously: dict[str, tuple[str, int | None, bool]] = {}
    gpu_next = dict.fromkeys((binding.source.node_id for binding in config.sampling_sources), 0.0)
    gpu_previous: dict[str, tuple[str, int | None]] = {}
    notice_errors: dict[str, str | None] = {}
    dispatch_error: str | None = None
    if config.sampling_sources and sampling is None:
        raise ValueError("Configured GPU health sources require a scanner")
    while not stop_requested:
        for binding in config.sources:
            if stop_requested:
                break
            source = binding.source
            node = source.node_id
            if next_scan[node] > monotonic():
                continue
            state: tuple[str, int | None, bool]
            try:
                if config.detect_report_silence:
                    status = history.scan_next(
                        actor,
                        source,
                        first_seq=binding.first_seq,
                        max_messages=maximum,
                        detect_received_silence=True,
                    )
                else:
                    status = history.scan_next(
                        actor, source, first_seq=binding.first_seq, max_messages=maximum
                    )
            except DomainError as error:
                state = (error.code, None, False)
                next_scan[node] = monotonic() + config.poll_seconds
                if previously.get(node) != state:
                    print(
                        json.dumps({"node_id": node, "state": "failed", "error_code": error.code}),
                        flush=True,
                    )
            else:
                state = (status.state, status.missing_seq, status.received_silence)
                next_scan[node] = (
                    monotonic() if status.state == "more" else monotonic() + config.poll_seconds
                )
                if status.saved or previously.get(node) != state:
                    print(status.model_dump_json(), flush=True)
                if notices is not None and not stop_requested:
                    try:
                        queued = notices.capture(status)
                    except DomainError as error:
                        if notice_errors.get(node) != error.code:
                            print(
                                json.dumps(
                                    {
                                        "node_id": node,
                                        "component": "reception_notice",
                                        "state": "failed",
                                        "error_code": error.code,
                                    }
                                ),
                                flush=True,
                            )
                        notice_errors[node] = error.code
                    else:
                        notice_errors[node] = None
                        if queued:
                            print(
                                json.dumps(
                                    {
                                        "node_id": node,
                                        "component": "reception_notice",
                                        "queued": queued,
                                    }
                                ),
                                flush=True,
                            )
            previously[node] = state
        for binding in config.sampling_sources:
            node = binding.source.node_id
            if stop_requested or gpu_next[node] > monotonic():
                continue
            assert sampling is not None
            gpu_state: tuple[str, int | None]
            try:
                gpu_status = sampling.scan_next(
                    actor, binding.source, first_seq=binding.first_seq, max_messages=maximum
                )
            except DomainError as error:
                gpu_state = (error.code, None)
                gpu_next[node] = monotonic() + config.poll_seconds
                if gpu_previous.get(node) != gpu_state:
                    print(
                        json.dumps(
                            {
                                "node_id": node,
                                "component": "gpu_sampling",
                                "state": "failed",
                                "error_code": error.code,
                            }
                        ),
                        flush=True,
                    )
            else:
                gpu_state = (gpu_status.state, gpu_status.missing_seq)
                gpu_next[node] = (
                    monotonic() if gpu_status.state == "more" else monotonic() + config.poll_seconds
                )
                if (
                    gpu_status.incidents_changed
                    or getattr(gpu_status, "presence_incidents_changed", 0)
                    or gpu_previous.get(node) != gpu_state
                ):
                    print(
                        json.dumps(
                            {"component": "gpu_sampling", **gpu_status.model_dump(mode="json")}
                        ),
                        flush=True,
                    )
            gpu_previous[node] = gpu_state
        if notices is not None and not stop_requested:
            try:
                delivered = notices.dispatch_due(lambda: stop_requested)
            except DomainError as error:
                if dispatch_error != error.code:
                    print(
                        json.dumps(
                            {
                                "component": "reception_notice",
                                "state": "failed",
                                "error_code": error.code,
                            }
                        ),
                        flush=True,
                    )
                dispatch_error = error.code
            else:
                dispatch_error = None
                if delivered is not None and any(delivered.values()):
                    print(json.dumps({"component": "reception_notice", **delivered}), flush=True)
        resume = min((*next_scan.values(), *gpu_next.values()))
        if notices is not None and notices.next_due_at is not None:
            resume = min(
                resume,
                monotonic() + max(0.0, (notices.next_due_at - notices.clock()).total_seconds()),
            )
        while not stop_requested and monotonic() < resume:
            sleep(max(0.0, min(0.1, resume - monotonic())))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--capture-through", type=int, metavar="SEQ")
    mode.add_argument("--scan-next", action="store_true")
    mode.add_argument("--scan-prefix", action="store_true")
    mode.add_argument("--run", action="store_true")
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--validate-worker", action="store_true")
    mode.add_argument("--test-notice", metavar="NODE")
    parser.add_argument("--test-id", type=UUID)
    parser.add_argument("--first-seq", type=int)
    parser.add_argument("--max-messages", type=int)
    parser.add_argument("--before-seq", type=int)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args(argv)
    if args.test_id is not None and not args.test_notice:
        parser.error("--test-id requires --test-notice")
    if args.list and args.max_messages is not None:
        parser.error("--max-messages requires a scan or capture mode")
    if not args.list and (args.before_seq is not None or args.limit is not None):
        parser.error("--before-seq and --limit require --list")
    if args.scan_next != (args.first_seq is not None):
        parser.error("--first-seq is required for --scan-next")
    if args.first_seq is not None and not 1 <= args.first_seq <= MAX_ARCHIVE_SEQ:
        parser.error("--first-seq must be a valid sequence")
    if args.capture_through is not None and not 1 <= args.capture_through <= MAX_ARCHIVE_SEQ:
        parser.error("--capture-through requires a valid committed sequence")
    maximum = (
        MAX_SAVED_GAPS if args.scan_next or args.scan_prefix or args.run else MAX_PREVIEW_MESSAGES
    )
    if args.max_messages is not None and not 1 <= args.max_messages <= maximum:
        parser.error("--max-messages must be within the archive preview range")
    if args.limit is not None and not 1 <= args.limit <= MAX_SAVED_GAPS:
        parser.error("--limit must be within the history read range")
    engine = None
    try:
        config = (
            read_private(args.config, GapHistoryWorkerConfig)
            if args.run or args.validate_worker or args.test_notice
            else read_private(args.config, GapHistoryConfig)
        )
        notice_config = (
            read_private(config.notice_config, ReportingNoticeConfig)
            if isinstance(config, GapHistoryWorkerConfig) and config.notice_config is not None
            else None
        )
        notice_settings = None
        if notice_config is not None and notice_config.enabled:
            notice_settings = read_private(
                notice_config.slack_settings, LocalSlackSettings
            ).settings()
            if (
                not notice_settings.configured
                or notice_settings.team_id != notice_config.namespace.namespace
            ):
                raise ValueError("Reception notice workspace differs from Slack settings")
        if args.validate_worker:
            assert isinstance(config, GapHistoryWorkerConfig)
            print(
                json.dumps(
                    {
                        "state": "configuration_valid",
                        "enabled": config.enabled,
                        "notices_configured": notice_config is not None,
                    }
                )
            )
            return 0
        if isinstance(config, GapHistoryWorkerConfig) and not config.enabled:
            print(json.dumps({"state": "paused", "database_accessed": False}))
            return 0
        url = make_url(config.database_url.get_secret_value())
        if url.get_backend_name() == "sqlite" and not Path(url.database or "").is_file():
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Existing migrated database is required", 503
            )
        engine = build_engine(config.database_url.get_secret_value())
        check_database(engine)
        sessions = session_factory(engine)
        history = ReportingGapHistoryService(
            ActivityPreviewService(sessions, VegaUsageArchive(sessions))
        )
        actor = ActorContext(actor_id=config.actor_id, request_id="reporting-gap-history")
        if isinstance(config, GapHistoryWorkerConfig):
            notices = None
            if notice_config is not None and notice_config.enabled:
                assert notice_settings is not None
                notices = build_reporting_notice_runner(
                    history,
                    notice_config,
                    sources=tuple(binding.source for binding in config.sources),
                    slack=notice_settings,
                )
            if args.test_notice:
                if notices is None:
                    raise DomainError("NOT_CONFIGURED", "Reception notices are paused", 503)
                source = next(
                    (b.source for b in config.sources if b.source.node_id == args.test_notice), None
                )
                if source is None:
                    raise DomainError("PERMISSION_DENIED", "Node is outside the notice scope", 403)
                handles = notices.service.delivery_test(source, args.test_id or uuid4())
                queued = notices.queue(handles)
                result = notices.dispatch_due()
                print(
                    json.dumps(
                        {
                            "state": "delivery_test",
                            "queued": queued,
                            "delivery": result,
                            "outage_reported": False,
                        }
                    )
                )
                return int(bool(result and result["needs_attention"]))
            sampling = (
                SamplingHistoryService(
                    history.preview.source,
                    VegaGpuHardwareObservations(sessions),
                    presence_enabled=config.track_gpu_presence,
                )
                if config.sampling_sources
                else None
            )
            _run_scans(
                history, actor, config, args.max_messages or MAX_SAVED_GAPS, sampling, notices
            )
        elif args.scan_prefix:
            print(
                history.scan_prefix(
                    actor, config.source, max_messages=args.max_messages or MAX_SAVED_GAPS
                ).model_dump_json()
            )
        elif args.scan_next:
            print(
                history.scan_next(
                    actor,
                    config.source,
                    first_seq=args.first_seq,
                    max_messages=args.max_messages or MAX_SAVED_GAPS,
                ).model_dump_json()
            )
        elif args.capture_through is not None:
            print(
                history.capture(
                    actor,
                    config.source,
                    through_seq=args.capture_through,
                    max_messages=args.max_messages
                    if args.max_messages is not None
                    else MAX_SAVED_GAPS,
                ).model_dump_json()
            )
        else:
            records = history.latest(
                actor,
                config.source,
                before_seq=args.before_seq,
                limit=args.limit if args.limit is not None else MAX_SAVED_GAPS,
            )
            print(json.dumps({"records": [record.model_dump(mode="json") for record in records]}))
        return 0
    except (ValueError, OSError, DomainError, SQLAlchemyError) as error:
        code = (
            error.code
            if isinstance(error, DomainError)
            else (
                "DEPENDENCY_UNAVAILABLE"
                if isinstance(error, SQLAlchemyError)
                else "CONFIGURATION_ERROR"
            )
        )
        print(json.dumps({"state": "failed", "error_code": code}), file=sys.stderr)
        return 2
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
