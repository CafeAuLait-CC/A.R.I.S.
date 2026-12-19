import csv
import io
import json
import os
import select as io_ready
import signal
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Event
from time import monotonic
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.apps.api.main import create_app
from aris.apps.composition.daily_coverage import (
    prepare_day_revision,
    verify_daily_coverage,
    verify_day_revision,
)
from aris.apps.composition.lyra import build_lyra_components
from aris.apps.composition.lyra_coverage import (
    CoverageBuildTarget,
    LyraCoverageRuntimeConfig,
    build_lyra_coverage_components,
)
from aris.apps.composition.weekly_retention import _health_checked_prefix, preview_week_retention
from aris.apps.ops.weekly_coverage import WeeklyCoverageConfig, main, run_periodic, run_tick
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.scheduler.schemas import SchedulerContext
from aris.interfaces.commands.auth import BoundSubjectTokens, UserTokenBinding
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.weekly_digest import combined_week_slack_preview
from aris.interfaces.usage.combined_week_export import combined_week_csv, combined_week_html
from aris.interfaces.usage.service import UsageHistorySurface
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.reporting_gap_history_schemas import ReportingGapScanPosition
from aris.modules.lyra.reporting_gaps import ReportingPoint
from aris.modules.lyra.usage_history_service import UsageHistoryService
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.combined_coverage_week import combine_coverage_week
from aris.modules.nova.coverage_schedule_models import (
    CoveragePeriodResultRow,
    CoverageScheduleRow,
    DailyCoveragePeriodResultRow,
    VerifiedDailyCoverageRevisionRow,
)
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    DailyCoverageEvidence,
    DailyCoveragePeriodResult,
)
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.report_calendar import WeeklyReportPlan, weekly_report_period
from aris.modules.nova.weekly_coverage import weekly_coverage_target
from aris.modules.vega import service as vega_service
from aris.modules.vega.models import AgentMessage
from aris.modules.vega.storage_schemas import RetentionPrefixPreview
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from tests import test_telemetry
from tests.test_administration import NOW
from tests.test_heartbeat import beat, heartbeat
from tests.test_historical_usage_facts import owner, ownership
from tests.test_recorded_usage import reading_service
from tests.test_resource_telemetry import put, resource_batch
from tests.test_stable_recording_worker import (
    admin_state,
    derivations,
    history_state,
    ledger,
    partition_recording,
    stable_config,
)

__all__ = ["admin_state", "derivations", "history_state", "ledger", "partition_recording"]
CONTEXT = SchedulerContext(request_id="fixture-weekly-coverage")


@pytest.fixture
def on_time_weekly_recording(monkeypatch, request):
    from tests import test_partition_recording as partition_fixtures
    from tests import test_usage_derivations as derivation_fixtures
    from tests import test_usage_ledger as ledger_fixtures

    options = getattr(request, "param", {})
    receipt_seconds = options.get("receipt_seconds", 180) if isinstance(options, dict) else 180

    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            receipt = NOW + timedelta(seconds=receipt_seconds)
            return receipt.astimezone(tz) if tz is not None else receipt.replace(tzinfo=None)

    with monkeypatch.context() as clock:
        if isinstance(options, dict) and "owner_accounting" in options:
            continuity = derivation_fixtures.UsageContinuityRule
            clock.setattr(
                derivation_fixtures,
                "UsageContinuityRule",
                lambda **values: continuity(owner_accounting=options["owner_accounting"], **values),
            )
        clock.setattr(vega_service, "datetime", FixtureClock)
        clock.setattr(test_telemetry, "datetime", FixtureClock)
        clock.setattr(partition_fixtures, "datetime", FixtureClock)
        clock.setattr(derivation_fixtures, "datetime", FixtureClock)
        clock.setattr(ledger_fixtures, "datetime", FixtureClock)
        return request.getfixturevalue("partition_recording")


@pytest.mark.skipif(os.name != "posix", reason="native Unix signal contract")
def test_native_idle_worker_stops_with_single_and_repeated_signals(
    partition_recording, settings, tmp_path
):
    today = datetime.now(UTC).date()
    future = today + timedelta(days=7 - today.weekday())
    schedules, _, definition, _, _ = setup(partition_recording, settings, first_week=future)
    personal = definition.model_copy(
        update={"calendar": definition.calendar.model_copy(update={"report_type": "usage.mine"})}
    )
    daily = definition.model_copy(update={"daily_rollups": True})
    config = WeeklyCoverageConfig(
        enabled=True,
        environment="test",
        database_url=settings.database_url,
        plans=(definition, personal, daily),
        poll_seconds=60,
    )
    path = tmp_path / "weekly-native.json"
    path.write_text(
        json.dumps(
            {
                **config.model_dump(mode="json"),
                "database_url": config.database_url.get_secret_value(),
            }
        )
    )
    path.chmod(0o600)
    with schedules.sessions() as db:
        before = UsageLedgerRepository(db).head("node-a")
    root = Path(__file__).resolve().parents[1]
    for number, (received, count) in enumerate(
        ((signal.SIGTERM, 1), (signal.SIGINT, 1), (signal.SIGTERM, 256), (signal.SIGINT, 256))
    ):
        stack = tmp_path / f"signal-{number}.log"
        code = (
            "import faulthandler,signal,runpy,sys; f=open(sys.argv[2],'ab'); "
            "faulthandler.register(signal.SIGUSR1,file=f,all_threads=True); "
            "sys.argv=['weekly','--config',sys.argv[1],'--run']; "
            "runpy.run_module('aris.apps.ops.weekly_coverage',run_name='__main__')"
        )
        process = subprocess.Popen(
            [
                str(root / "scripts/uv"),
                "run",
                "--no-sync",
                "python",
                "-c",
                code,
                str(path),
                str(stack),
            ],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        target = None
        try:
            ready = set()
            expected = {str(plan.id) for plan in config.plans}
            output = b""
            deadline = monotonic() + 15
            while ready != expected:
                assert io_ready.select([process.stdout], [], [], max(0, deadline - monotonic()))[
                    0
                ], "native worker did not report ready"
                chunk = os.read(process.stdout.fileno(), 65536)
                assert chunk, "native worker stopped before both plans were ready"
                lines = (output + chunk).split(b"\n")
                output = lines.pop()
                for line in lines:
                    for item in json.loads(line)["plans"]:
                        expected_state = (
                            "future_day" if item["schedule_id"] == str(daily.id) else "caught_up"
                        )
                        assert item["state"] == expected_state
                        ready.add(item["schedule_id"])
            candidates = []
            for row in subprocess.check_output(
                ["ps", "-axo", "pid=,pgid=,uid=,command="], text=True
            ).splitlines():
                parts = row.split(maxsplit=3)
                if (
                    len(parts) == 4
                    and int(parts[1]) == process.pid
                    and int(parts[2]) == os.getuid()
                    and str(path) in parts[3]
                    and "faulthandler" in parts[3]
                    and "python" in parts[3].split()[0].lower()
                ):
                    candidates.append(int(parts[0]))
            assert len(candidates) == 1
            target = candidates[0]
            began = monotonic()
            for _ in range(count):
                try:
                    if os.getpgid(target) != process.pid:
                        break
                    os.kill(target, received)
                except ProcessLookupError:
                    break
            try:
                _, error = process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                if target is not None and os.getpgid(target) == process.pid:
                    os.kill(target, signal.SIGUSR1)
                raise
            assert process.returncode == 0, error
            assert monotonic() - began < 3, "shutdown must interrupt the calendar wait"
        finally:
            if process.poll() is None:
                try:
                    group = os.getpgid(process.pid)
                except ProcessLookupError:
                    pass
                else:
                    assert group == process.pid
                    os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=5)
    with schedules.sessions() as db:
        assert UsageLedgerRepository(db).head("node-a") == before
        assert db.scalar(select(func.count()).select_from(CoverageScheduleRow)) == len(config.plans)
        assert db.scalar(select(func.count()).select_from(CoveragePeriodResultRow)) == 0


def setup(state, settings, *, first_week=date(2026, 11, 16)):
    _, actor, _, _ = reading_service(state[2])
    clock = state[4]
    clock["now"] = max(clock["now"], datetime(2026, 11, 23, 1, tzinfo=UTC))
    runtime = stable_config(state)
    graph = build_lyra_components(state[0].sessions, runtime, clock=lambda: clock["now"])
    for _ in range(8):
        assert not graph.run_once()["failures"]
    producer = graph.pump.pipelines[0]
    cfg = ProcessingCoverageConfiguration(
        method="indexed_sampled_residency_edges",
        trace=producer.configuration.trace,
        recording=runtime.recording,
        gpu_uuids=("GPU-a",),
    )
    calendar = WeeklyReportPlan(
        namespace="fixture-weekly-coverage",
        report_type="usage.node",
        owner_id=actor.actor_id,
        scope={"type": "node", "id": "node-a"},
        timezone="UTC",
        first_week=first_week,
    )
    definition = CoverageScheduleDefinition(calendar=calendar, configuration=cfg)
    config = WeeklyCoverageConfig(
        enabled=True,
        environment="test",
        database_url=settings.database_url,
        plans=(definition,),
        transaction_timeout_ms=30000,
    )
    schedules = CoverageScheduleService(state[0].sessions, enabled=True, clock=lambda: clock["now"])
    return schedules, config, definition, clock, graph


def finite(schedules, definition, week):
    period = weekly_report_period(definition.calendar, week)
    target = weekly_coverage_target(
        definition.calendar, period, definition.configuration, now=schedules._now()
    )
    return build_lyra_coverage_components(
        schedules.sessions,
        LyraCoverageRuntimeConfig(
            enabled=True,
            configuration=definition.configuration,
            target=CoverageBuildTarget(id=target.id, query=target.query),
            prepare_prefix=True,
        ),
        clock=schedules.clock,
    )


def drain(schedules, config):
    for _ in range(16):
        value = run_tick(config, schedules, clock=schedules.clock)
        assert not value["needs_attention"], value
        item = value["plans"][0]
        if item["state"] == "snapshot_saved":
            return item["result"]
    pytest.fail("finite weekly steps did not finish")


def test_reporting_scan_preserves_the_earliest_unverified_health_pair():
    prefix = RetentionPrefixPreview(
        first_seq=8, through_seq=12, stop_reason="protected_sequence", stopped_before_seq=13
    )

    def scanned(first, last):
        observed = datetime(2026, 1, 1, tzinfo=UTC)
        draft = ReportingGapScanPosition.model_construct(
            source=UsageArchiveHeadQuery(agent_id="agent-a", node_id="node-a"),
            first_seq=first,
            last_report=ReportingPoint(
                seq=str(last),
                kind="heartbeat",
                fingerprint="1" * 64,
                observed_at=observed,
                received_at=observed,
            ),
            uncertain_clock_pairs=0,
            fingerprint="0" * 64,
        )
        return ReportingGapScanPosition.model_validate(
            {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
        )

    absent = _health_checked_prefix(prefix, None)
    assert absent.first_seq is None and absent.stopped_before_seq == 8
    late = _health_checked_prefix(prefix, scanned(8, 13))
    assert late == absent
    partial = _health_checked_prefix(prefix, scanned(7, 10))
    assert (partial.first_seq, partial.through_seq, partial.stopped_before_seq) == (8, 10, 11)
    assert _health_checked_prefix(prefix, scanned(1, 12)) == prefix


@pytest.mark.parametrize("producer", ("none", "matching", "other_calendar"))
def test_periodic_report_waits_until_due_and_retries_only_unfinished_work(
    partition_recording, settings, monkeypatch, producer
):
    import aris.apps.ops.weekly_coverage as operator

    schedules, config, definition, clock, _ = setup(partition_recording, settings)
    daily = definition.model_copy(update={"daily_rollups": True})
    config = config.model_copy(update={"plans": (daily,), "poll_seconds": 60})
    due = datetime(2026, 11, 23, 0, 5, tzinfo=UTC)
    initial = due - timedelta(hours=6)
    tomorrow = due + timedelta(days=1)
    grace_remaining = 37 if producer == "matching" else 0
    retry_start = due + timedelta(seconds=grace_remaining)
    restarted = retry_start + timedelta(minutes=2)
    clock["now"] = initial
    external_stop = Event()
    expected_ticks = iter(
        (
            (initial, "future_day", due),
            *(((due, "waiting_source", retry_start),) if grace_remaining else ()),
            (retry_start, "waiting", None),
            (retry_start + timedelta(minutes=1), "failed", None),
            (restarted, "day_saved", None),
            (restarted, "daily_report_saved", None),
            (restarted, "future_day", tomorrow),
        )
    )
    delays = []

    class CalendarWait(operator.Condition):
        def wait_for(self, predicate, timeout=None):
            if predicate():
                return True
            assert timeout is not None and timeout > 0
            delays.append(timeout)
            clock["now"] += timedelta(seconds=timeout)
            if clock["now"] == tomorrow:
                external_stop.set()
            return predicate()

    def tick(plan_config, service, **options):
        assert plan_config.plans == (daily,)
        assert options == ({"wait_for_stream": True} if producer == "matching" else {})
        now, state, due_at = next(expected_ticks)
        assert service.clock() == now
        plan = {"state": state}
        if due_at:
            plan["retry_at" if state == "waiting_source" else "due_at"] = due_at.isoformat()
        return {
            "plans": [plan],
            "needs_attention": state == "failed",
            "made_progress": state in ("day_saved", "daily_report_saved"),
        }

    monkeypatch.setattr(operator, "Condition", CalendarWait)
    monkeypatch.setattr(operator, "run_tick", tick)

    class Digests:
        notifications = 0

        def notify(self):
            self.notifications += 1

        def run(self, stopping, emit):
            pass

    digests = Digests()
    current = Digests() if producer != "none" else None
    sources = frozenset(
        {
            (
                daily.configuration.fingerprint,
                daily.calendar.timezone if producer != "other_calendar" else "America/Vancouver",
            )
        }
    )
    assert (
        run_periodic(
            config,
            schedules,
            external_stop.is_set,
            lambda _: None,
            digests,
            current_coverage=current,
            consolidation_sources=sources,
        )
        == 0
    )
    assert digests.notifications == 2  # One committed week and one normal shutdown wake.
    assert delays == (
        [21600, grace_remaining, 60, 60, 86280 - grace_remaining]
        if grace_remaining
        else [21600, 60, 60, 86280]
    )
    assert next(expected_ticks, None) is None


@pytest.mark.parametrize("during_tick", (False, True))
@pytest.mark.parametrize("hint_state", ("advanced", "window_reached"))
def test_matching_source_progress_wakes_only_an_unfinished_report(
    partition_recording, settings, monkeypatch, during_tick, hint_state
):
    import aris.apps.ops.weekly_coverage as operator

    schedules, config, definition, clock, _ = setup(partition_recording, settings)
    definition = definition.model_copy(update={"daily_rollups": True})
    config = config.model_copy(update={"plans": (definition,), "poll_seconds": 60})
    started, released, second, future, unexpected, stop = (Event() for _ in range(6))
    ticks = []

    def tick(*args, **options):
        assert options == {"wait_for_stream": True}
        ticks.append(True)
        if len(ticks) == 1:
            started.set()
            assert released.wait(3)
            return {
                "plans": [{"state": "waiting", "error_code": "COVERAGE_SOURCE_NOT_CAUGHT_UP"}],
                "made_progress": False,
            }
        if len(ticks) == 2:
            second.set()
            return {"plans": [{"state": "day_saved"}], "made_progress": True}
        if len(ticks) == 3:
            future.set()
        else:
            unexpected.set()
        return {
            "plans": [
                {"state": "future_day", "due_at": (clock["now"] + timedelta(days=1)).isoformat()}
            ],
            "made_progress": False,
        }

    class Producer:
        def notify(self):
            pass

        def run(self, stopping, emit):
            def hint(node):
                emit(
                    {
                        "state": "current_coverage_processed",
                        "plans": [{"state": hint_state, "node_id": node}],
                    }
                )

            try:
                assert started.wait(3)
                hint("unrelated-node")
                if during_tick:
                    hint(definition.calendar.scope.id)
                released.set()
                if not during_tick:
                    assert not second.wait(0.15), "Another node woke an unfinished report"
                    hint(definition.calendar.scope.id)
                assert second.wait(3), "Matching progress was lost or waited for a 60-second retry"
                assert future.wait(3)
                hint(definition.calendar.scope.id)
                assert not unexpected.wait(0.15), "Completed work woke before tomorrow's deadline"
            finally:
                released.set()
                stop.set()

    monkeypatch.setattr(operator, "run_tick", tick)
    assert (
        run_periodic(
            config,
            schedules,
            stop.is_set,
            lambda _: None,
            current_coverage=Producer(),
            consolidation_sources=frozenset(
                {(definition.configuration.fingerprint, definition.calendar.timezone)}
            ),
        )
        == 0
    )
    assert len(ticks) == 3 and not unexpected.is_set()


def test_source_driven_retry_has_a_minute_backstop_and_legacy_admission_keeps_fast_retry():
    from aris.apps.ops.weekly_coverage import _periodic_wait_seconds

    result = {"plans": [{"state": "waiting", "error_code": "COVERAGE_SOURCE_NOT_CAUGHT_UP"}]}
    assert _periodic_wait_seconds(result, lambda: NOW, 60, source_driven=True) == 60
    assert _periodic_wait_seconds(result, lambda: NOW, 60) == 1


def test_failing_weekly_plan_pauses_without_blocking_the_other_plan(
    partition_recording, settings, monkeypatch
):
    import aris.apps.ops.weekly_coverage as operator

    schedules, config, failed, _, _ = setup(partition_recording, settings)
    healthy = failed.model_copy(
        update={"calendar": failed.calendar.model_copy(update={"report_type": "usage.mine"})}
    )
    config = config.model_copy(update={"plans": (failed, healthy), "poll_seconds": 1})
    failure_started, healthy_advanced, stop = Event(), Event(), Event()
    attempts = 0
    logs = []

    def tick(plan_config, _):
        nonlocal attempts
        (plan,) = plan_config.plans
        if plan.id == failed.id:
            attempts += 1
            failure_started.set()
            assert healthy_advanced.wait(3), "healthy plan waited on a failing transaction"
            return {"state": "failed", "needs_attention": True, "made_progress": False}
        assert plan.id == healthy.id and failure_started.wait(3)
        healthy_advanced.set()
        return {"state": "source_built", "needs_attention": False, "made_progress": False}

    def emit(value):
        logs.append(value)
        if value["state"] == "plan_retry_paused":
            stop.set()

    monkeypatch.setattr(operator, "run_tick", tick)
    assert run_periodic(config, schedules, stop.is_set, emit) == 1
    assert attempts == 3 and healthy_advanced.is_set()
    assert [value["schedule_id"] for value in logs if value["state"] == "plan_retry_paused"] == [
        str(failed.id)
    ]


def test_disabled_validate_and_status_do_not_create_plans_or_databases(
    tmp_path, monkeypatch, capsys
):
    import aris.apps.ops.weekly_coverage as operator

    path = tmp_path / "weekly-private.json"
    database = tmp_path / "missing.db"
    cfg = WeeklyCoverageConfig(database_url="sqlite+pysqlite:///" + str(database))
    path.write_text(
        json.dumps(
            {**cfg.model_dump(mode="json"), "database_url": cfg.database_url.get_secret_value()}
        )
    )
    path.chmod(0o600)
    monkeypatch.setattr(
        operator, "build_engine", lambda *_: pytest.fail("disabled/validation connected")
    )
    assert main(["--config", str(path), "--once"]) == 0
    assert not json.loads(capsys.readouterr().out)["database_accessed"]
    assert main(["--config", str(path), "--validate"]) == 0
    assert not json.loads(capsys.readouterr().out)["database_accessed"]
    assert main(["--config", str(path), "--status"]) == 2
    assert "DEPENDENCY_UNAVAILABLE" in capsys.readouterr().err
    assert not database.exists()
    path.chmod(0o644)
    assert main(["--config", str(path), "--validate"]) == 2
    assert "CONFIGURATION_ERROR" in capsys.readouterr().err


def test_restart_resumes_original_steps_and_saved_snapshot_cursor_without_promoting_quality(
    on_time_weekly_recording, settings
):
    schedules, config, definition, clock, _ = setup(on_time_weekly_recording, settings)
    assert schedules.select(CONTEXT, definition, status_only=True) is None
    for _ in range(2):
        schedules = CoverageScheduleService(
            schedules.sessions, enabled=True, clock=lambda: clock["now"]
        )
        step = run_tick(config, schedules, clock=schedules.clock)
        assert not step["needs_attention"]
        assert schedules.select(CONTEXT, definition, status_only=True).next_week == date(
            2026, 11, 16
        )
        clock["now"] += timedelta(seconds=1)
    result = drain(schedules, config)
    assert result["coverage"] == "partial" and result["recorded_microseconds"] == 135000000
    assert result["total_usage_microseconds"] is None and not result["current_quota_authorization"]
    status = schedules.select(CONTEXT, definition, status_only=True)
    assert status.next_week == date(2026, 11, 23) and status.revision == 2
    assert run_tick(config, schedules, clock=schedules.clock)["plans"][0]["state"] == "caught_up"
    assert (
        schedules.complete(
            CONTEXT,
            definition,
            date(2026, 11, 16),
            finite(schedules, definition, date(2026, 11, 16)).service,
        ).model_dump(mode="json")
        == result
    )
    clock["now"] = datetime(2026, 11, 30, 1, tzinfo=UTC)
    later = drain(schedules, config)
    assert later["coverage"] in ("partial", "unknown") and later["total_usage_microseconds"] is None
    assert schedules.select(CONTEXT, definition, status_only=True).next_week == date(2026, 11, 30)
    daily = definition.model_copy(
        update={
            "daily_rollups": True,
            "calendar": definition.calendar.model_copy(update={"first_week": date(2026, 11, 23)}),
        }
    )
    assert schedules.select(CONTEXT, daily) is not None
    reader = CoverageScheduleReader(schedules.sessions, (daily.id,))
    actor = ActorContext(actor_id=definition.calendar.owner_id, request_id="archived-week-read")
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(CoveragePeriodResultRow)) == 2
        from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository

        referenced = tuple(
            UUID(value) for value in db.scalars(select(CoveragePeriodResultRow.snapshot_id))
        )
        assert CoverageScheduleRepository(db).snapshot_reference_counts(referenced) == {
            id: 1 for id in referenced
        }
        archived = reader.combined_report_in_transaction(
            db, actor, node_ids=("node-a",), week=date(2026, 11, 16)
        )
        (node,) = archived.nodes
        assert str(node.report_id) == result["id"]
        assert node.verified_usage_microseconds == result["verified_usage_microseconds"]
        assert archived.coverage == "partial" and archived.total_usage_microseconds is None
        assert node.verified_retained_gap_microseconds is None
        assert result["fingerprint"] in combined_week_csv(archived)
        current = reader.combined_report_in_transaction(
            db, actor, node_ids=("node-a",), week=date(2026, 11, 23)
        )
        assert current.nodes[0].coverage == "missing"


def test_closed_days_survive_restart_and_feed_weekly_report_without_raw_samples(
    partition_recording, settings, monkeypatch
):
    schedules, config, legacy, _, _ = setup(partition_recording, settings)
    definition = CoverageScheduleDefinition.model_validate(
        {**legacy.model_dump(mode="json"), "daily_rollups": True}
    )
    assert definition.id != legacy.id and "daily_rollups" not in legacy.model_dump()
    config = config.model_copy(update={"plans": (definition,)})
    week = definition.calendar.first_week
    targets = daily_coverage_targets(definition, week)
    assert [target.day for target in targets] == [
        week + timedelta(days=offset) for offset in range(7)
    ]
    initial = schedules.select(CONTEXT, definition)
    before_due = run_tick(
        config,
        schedules,
        status_only=True,
        clock=lambda: targets[0].scheduled_for - timedelta(seconds=1),
    )["plans"][0]
    assert before_due["state"] == "future_day" and before_due["saved_days"] == 0
    with pytest.raises(DomainError) as missing:
        schedules.complete_daily(CONTEXT, definition, week)
    assert missing.value.code == "COVERAGE_BUILD_PENDING"
    saved = []
    pending_checked = False
    engine = schedules.sessions.kw["bind"]

    def no_status_writes(conn, cursor, statement, parameters, context, executemany):
        assert statement.split(None, 1)[0].upper() in {"SELECT", "SHOW", "SET", "BEGIN"}

    for _ in range(64):
        tick = run_tick(config, schedules, clock=schedules.clock)
        assert not tick["needs_attention"], tick
        progress = tick["plans"][0]
        if not pending_checked and progress["state"] == "source_built":
            event.listen(engine, "before_cursor_execute", no_status_writes)
            try:
                status = run_tick(config, schedules, status_only=True)["plans"][0]
                with schedules.sessions() as db:
                    actor = ActorContext(
                        actor_id=definition.calendar.owner_id, request_id="daily-portal-progress"
                    )
                    portal = CoverageScheduleReader(
                        schedules.sessions,
                        (definition.id,),
                        clock=schedules.clock,
                        include_node_for_personal=True,
                    )
                    daily = (
                        portal.read_in_transaction(db, actor, node_id="node-a", mode="mine")
                        .items[0]
                        .daily
                    )
            finally:
                event.remove(engine, "before_cursor_execute", no_status_writes)
            assert status["state"] == "pending" and status["day"] == progress["day"]
            assert status["build"]["state"] == "pending"
            persisted = status["build"]["progress"]
            worker = progress["build"]["progress"]
            assert persisted["processed_revision"] == worker["processed_revision"]
            assert 0 < persisted["completed_steps"] <= persisted["total_steps"]
            assert persisted["last_step_at"] == worker["last_step_at"]
            assert persisted["last_step_at"] is not None
            assert daily is not None and daily.progress is not None
            assert daily.progress.completed_steps == persisted["completed_steps"]
            assert daily.progress.total_steps == persisted["total_steps"]
            assert (
                daily.progress.model_dump(mode="json")["last_step_at"] == persisted["last_step_at"]
            )
            assert daily.next_day == targets[0].day
            assert not any(day.saved or day.snapshot_id for day in daily.days)
            pending_checked = True
        if progress["state"] == "day_saved":
            saved.append(progress["day"])
            schedules = CoverageScheduleService(
                schedules.sessions, enabled=True, clock=schedules.clock
            )
        if len(saved) == len(targets):
            break
    else:
        pytest.fail("Daily coverage did not converge")
    assert saved == [target.day.isoformat() for target in targets]
    assert pending_checked
    with schedules.sessions() as db:
        daily = portal.read_in_transaction(db, actor, node_id="node-a", mode="node").items[0].daily
    assert daily is not None and daily.state == "days_saved"
    assert daily.next_day is daily.next_due_at is daily.progress is None
    assert [day.snapshot_id for day in daily.days] == [target.snapshot_id for target in targets]
    assert schedules.select(CONTEXT, definition, status_only=True) == initial

    complete = CoverageScheduleRepository.complete_daily

    def fail_after_link(self, *args):
        complete(self, *args)
        self.session.flush()
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Injected failure after saving report", 503)

    def require_saved_data(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        assert "agent_messages" not in sql and "usage_window_snapshots" not in sql

    event.listen(engine, "before_cursor_execute", require_saved_data)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(CoverageScheduleRepository, "complete_daily", fail_after_link)
            failed = run_tick(config, schedules, clock=schedules.clock)
            assert failed["needs_attention"]
        assert schedules.select(CONTEXT, definition, status_only=True) == initial
        with schedules.sessions() as db:
            assert db.scalar(select(func.count()).select_from(DailyCoveragePeriodResultRow)) == 0
        step = run_tick(config, schedules, clock=schedules.clock)["plans"][0]
        assert step["state"] == "daily_report_saved"
        output = step["result"]
        assert schedules.complete_daily(CONTEXT, definition, week).model_dump(mode="json") == output
    finally:
        event.remove(engine, "before_cursor_execute", require_saved_data)

    report = output["report"]
    assert [source["snapshot_id"] for source in report["days"]] == [
        str(target.snapshot_id) for target in targets
    ]
    assert report["coverage"] == "partial"
    assert report["recorded_microseconds"] == 135000000
    assert report["total_usage_microseconds"] is None
    assert not report["missing_days"]

    final = schedules.select(CONTEXT, definition, status_only=True)
    assert final.revision == 2 and final.next_week == week + timedelta(days=7)
    assert str(final.last_result_id) == output["id"]
    actor = ActorContext(actor_id=definition.calendar.owner_id, request_id="closed-week")
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(DailyCoveragePeriodResultRow)) == 1
        assert db.scalar(select(func.count()).select_from(CoveragePeriodResultRow)) == 0
        plan = (
            CoverageScheduleReader(schedules.sessions, (definition.id,), clock=schedules.clock)
            .read_in_transaction(db, actor, node_id="node-a", mode="node")
            .items[0]
        )
        assert str(plan.last_result.report_id) == output["id"]
        assert plan.last_result.snapshot_id is None


def test_daily_weekly_exports_read_the_saved_report_and_respect_member_scope(
    on_time_weekly_recording, settings, monkeypatch
):
    partition_recording = on_time_weekly_recording
    schedules, config, legacy, _, _ = setup(partition_recording, settings)
    definition = CoverageScheduleDefinition.model_validate(
        {**legacy.model_dump(mode="json"), "daily_rollups": True, "session_occupancy": True}
    )
    config = config.model_copy(update={"plans": (definition,)})
    week = definition.calendar.first_week
    open_week = week + timedelta(days=7)
    open_period = weekly_report_period(definition.calendar, open_week)
    with monkeypatch.context() as current_week:
        current_week.setattr(schedules, "clock", lambda: open_period.end_at - timedelta(seconds=1))
        ongoing = preview_week_retention(schedules, definition, open_week)
    assert ongoing.blockers == ("week_still_open",) and ongoing.observations is None
    unbuilt = preview_week_retention(schedules, definition, week)
    assert unbuilt.blockers == ("week_report_missing",) and not unbuilt.deletion_enabled
    for _ in range(64):
        tick = run_tick(config, schedules, clock=schedules.clock)
        assert not tick["needs_attention"], tick
        step = tick["plans"][0]
        if step["state"] == "daily_report_saved":
            break
    else:
        pytest.fail("Daily weekly result was not saved")
    result = step["result"]
    sessions = result["report"]["session_evidence"]
    assert sessions["assessed_days"] == 7 and sessions["retained_microseconds"] == 0
    with schedules.sessions() as db:
        source = db.scalar(
            select(AgentMessage)
            .where(
                AgentMessage.node_id == definition.calendar.scope.id,
                AgentMessage.seq > definition.configuration.trace.initial_after_seq,
                AgentMessage.message_kind == "telemetry",
            )
            .order_by(AgentMessage.seq)
            .limit(1)
        )
        assert source is not None
        day, observation = source.observed_at.date(), source.id
    inspected = verify_daily_coverage(schedules, definition, day, transaction_timeout_ms=30000)
    assert inspected["original_evidence_reverified"] and not inspected["deletion_enabled"]
    assert inspected["report_fingerprint"] == result["fingerprint"]
    assert len(schedules.evidence_review(definition, week).pending_days) == 7
    assert inspected["checked_at"] is None
    checked = verify_daily_coverage(
        schedules, definition, day, transaction_timeout_ms=30000, record=True
    )
    review = schedules.evidence_review(definition, week)
    assert len(review.pending_days) == 6 and not review.deletion_enabled
    checked_statements = []

    def retention_reads(conn, cursor, statement, parameters, context, executemany):
        checked_statements.append(statement)

    with schedules.sessions() as db:
        engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", retention_reads)
    try:
        retirement = preview_week_retention(schedules, definition, week)
    finally:
        event.remove(engine, "before_cursor_execute", retention_reads)
    assert retirement.reviewed == review and not retirement.deletion_enabled
    assert retirement.observations.messages > 0
    assert definition.configuration.trace.consumer_id in {
        consumer.consumer_id for consumer in retirement.known_consumers
    }
    assert "partition-recording-fixture" in {
        consumer.consumer_id for consumer in retirement.known_consumers
    }
    assert "unsatisfied_daily_evidence_checks" in retirement.blockers
    assert retirement.payload_prefix is None
    assert "future_report_after_retirement" in retirement.remaining_checks
    assert len(retirement.daily_arrivals) == 7
    selected_day = next(value for value in retirement.daily_arrivals if value.day == day)
    assert selected_day.outside_freeze == 0 and selected_day.archive_read_at is not None
    for statement in checked_statements:
        assert statement.lstrip().split(maxsplit=1)[0].upper() in ("BEGIN", "SELECT", "SET")
        assert "agent_messages.payload" not in statement.lower()
    statements_by_day = [
        sql.lower() for sql in checked_statements if sql.lower().count("filter (where") == 7
    ]
    assert len(statements_by_day) == 1
    assert statements_by_day[0].count("from agent_messages") == 1
    assert "union all" not in statements_by_day[0]
    assert retirement.coverage_builds is not None
    assert retirement.coverage_builds.builds_without_saved_windows == 0
    assert not retirement.coverage_builds.truncated
    for unchecked in review.pending_days:
        verify_daily_coverage(
            schedules, definition, unchecked, transaction_timeout_ms=30000, record=True
        )
    review = schedules.evidence_review(definition, week)
    assert not review.pending_days
    checked_statements.clear()
    event.listen(engine, "before_cursor_execute", retention_reads)
    try:
        checked_retirement = preview_week_retention(schedules, definition, week)
    finally:
        event.remove(engine, "before_cursor_execute", retention_reads)
    assert checked_retirement.payload_prefix is not None, checked_retirement.blockers
    assert not checked_retirement.deletion_enabled
    assert any(
        "order by agent_messages.seq" in statement.lower() for statement in checked_statements
    )
    assert not any(
        "agent_messages.payload" in statement.lower() for statement in checked_statements
    )
    draft = build_lyra_coverage_components(
        schedules.sessions,
        LyraCoverageRuntimeConfig(
            enabled=True,
            configuration=definition.configuration,
            target=CoverageBuildTarget(
                id=uuid4(), query=daily_coverage_targets(definition, week)[0].query
            ),
            transaction_timeout_ms=30000,
        ),
        clock=schedules.clock,
    )
    assert draft.run_once()["state"] == "admitted"
    with_draft = preview_week_retention(schedules, definition, week)
    assert (
        with_draft.coverage_builds.reviewed_builds == retirement.coverage_builds.reviewed_builds + 1
    )
    assert with_draft.coverage_builds.builds_without_saved_windows == 1
    assert "coverage_builds_without_saved_windows" in with_draft.blockers
    assert with_draft.payload_prefix is None
    check = next(value for value in review.checked_days if value.day == day)
    assert check.day == day and check.checked_at.isoformat() == checked["checked_at"]
    evidence = DailyCoverageEvidence(**check.model_dump(exclude={"checked_at"}))
    assert schedules.save_evidence_check(definition, evidence) == check
    with pytest.raises(DomainError) as error:
        schedules.save_evidence_check(
            definition, evidence.model_copy(update={"snapshot_fingerprint": "0" * 64})
        )
    assert error.value.code == "CONFLICT"
    with schedules.sessions.begin() as db:
        db.execute(
            update(AgentMessage)
            .where(AgentMessage.id == observation)
            .values(received_at=retirement.end_at)
        )
    late_retirement = preview_week_retention(schedules, definition, week)
    assert late_retirement.observations.messages == retirement.observations.messages
    assert late_retirement.observations.late_arrivals == retirement.observations.late_arrivals + 1
    assert all(value.outside_freeze == 0 for value in late_retirement.daily_arrivals)
    assert "late_arrivals_need_review" not in late_retirement.blockers
    with schedules.sessions.begin() as db:
        db.execute(
            update(AgentMessage)
            .where(AgentMessage.id == observation)
            .values(received_at=selected_day.archive_read_at + timedelta(microseconds=1))
        )
    outside = preview_week_retention(schedules, definition, week)
    changed_day = next(value for value in outside.daily_arrivals if value.day == day)
    assert changed_day.outside_freeze == 1
    assert "late_arrivals_need_review" in outside.blockers
    assert "packets_outside_daily_freeze" in outside.blockers
    assert outside.reviewed == review and not outside.deletion_enabled
    day_end = next(
        value.query.end_at for value in daily_coverage_targets(definition, week) if value.day == day
    )
    assert selected_day.observation_end_at == day_end + timedelta(seconds=60)
    with schedules.sessions.begin() as db:
        db.execute(
            update(AgentMessage)
            .where(AgentMessage.id == observation)
            .values(observed_at=day_end + timedelta(seconds=30))
        )
    padded = preview_week_retention(schedules, definition, week)
    assert next(value for value in padded.daily_arrivals if value.day == day).outside_freeze == 1
    assert "packets_outside_daily_freeze" in padded.blockers and padded.payload_prefix is None
    # Simulate expired evidence in this test database only.
    with schedules.sessions.begin() as db:
        db.execute(delete(AgentMessage).where(AgentMessage.id == observation))
    with pytest.raises(DomainError):
        verify_daily_coverage(schedules, definition, day, transaction_timeout_ms=30000, record=True)
    assert schedules.evidence_review(definition, week) == review

    def no_reconstruction(conn, cursor, statement, parameters, context, executemany):
        assert not any(
            table in statement.lower()
            for table in ("agent_messages", "usage_ledger_entries", "usage_coverage_manifests")
        )

    timeline_engine = schedules.sessions.kw["bind"]
    event.listen(timeline_engine, "before_cursor_execute", no_reconstruction)
    try:
        timeline = schedules.saved_day_timeline(definition, day)
    finally:
        event.remove(timeline_engine, "before_cursor_execute", no_reconstruction)
    assert timeline.reference.day == day
    assert timeline.reference.rollup_fingerprint == check.rollup_fingerprint
    assert timeline.reference.snapshot_fingerprint == check.snapshot_fingerprint
    assert timeline.verified_short_gaps == ()
    assert (
        sum(cell.microseconds for cell in timeline.intervals if cell.state == "recorded")
        == timeline.verified_usage_microseconds
    )
    assert any(cell.state in {"unknown", "uncovered"} for cell in timeline.intervals)

    owner = str(definition.calendar.owner_id)
    member = str(partition_recording[2][2][2][4][1])
    role = str(uuid4())
    second_role, second_grant = str(uuid4()), str(uuid4())
    with schedules.sessions.begin() as db:
        permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_own"))
        full = db.scalar(select(Permission.id).where(Permission.name == "usage.read_all"))
        assert permission and full
        db.add(Role(id=role, name="fixture-weekly-member"))
        db.add(Role(id=second_role, name="fixture-weekly-second-node"))
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        db.add(RolePermission(role_id=second_role, permission_id=full))
        db.add(
            RoleBinding(
                id=second_grant,
                user_id=owner,
                role_id=second_role,
                scope_type="node",
                scope_id="node-b",
            )
        )
        db.add(
            RoleBinding(
                id=str(uuid4()), user_id=member, role_id=role, scope_type="node", scope_id="node-a"
            )
        )
        members = {
            identity.user_id: ExternalSubject(
                provider=identity.provider,
                namespace=identity.namespace,
                external_id=identity.external_id,
            )
            for identity in db.scalars(
                select(ExternalIdentity).where(ExternalIdentity.user_id.in_((owner, member)))
            )
        }
    second_input = definition.model_dump(mode="json")
    second_input["calendar"]["scope"]["id"] = "node-b"
    second_input["configuration"]["trace"].update(
        agent_id="agent-b", node_id="node-b", consumer_id="weekly-fixture-node-b"
    )
    second = CoverageScheduleDefinition.model_validate(second_input)
    assert schedules.select(CONTEXT, second) is not None
    current_plans = tuple(
        prior.model_copy(
            update={
                "calendar": prior.calendar.model_copy(
                    update={
                        "namespace": prior.calendar.namespace + "-current",
                        "first_week": week + timedelta(days=7),
                    }
                )
            }
        )
        for prior in (definition, second)
    )
    for current_plan in current_plans:
        assert schedules.select(CONTEXT, current_plan) is not None
    token_admin, token_member = str(uuid4()), str(uuid4())
    auth = BoundSubjectTokens(
        [
            UserTokenBinding(subject=members[owner], token=SecretStr(token_admin)),
            UserTokenBinding(subject=members[member], token=SecretStr(token_member)),
        ],
        reserved_tokens=[settings.read_token],
    )
    surface = UsageHistorySurface(
        UsageHistoryService(schedules.sessions, clock=schedules.clock),
        auth,
        ("node-a", "node-b"),
        saved_windows=UsageWindowReader(
            schedules.sessions, personal_node_projection=True, clock=schedules.clock
        ),
        coverage_plans=CoverageScheduleReader(
            schedules.sessions,
            tuple(plan.id for plan in current_plans),
            historical_plan_ids=(definition.id, second.id),
            include_node_for_personal=True,
            clock=schedules.clock,
        ),
        combined_weekly_reports=True,
    )
    app = create_app(
        settings,
        SlackSettings(_env_file=None, signing_secret="", bot_token="", team_id=""),
        usage_history=surface,
    )

    def only_report(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        for table in ("agent_messages", "usage_daily_rollups", "usage_window_snapshots"):
            assert table not in sql

    engine = schedules.sessions.kw["bind"]
    historical_reader = surface.coverage_plans
    assert historical_reader is not None
    with schedules.sessions() as db:
        actor = ActorContext(actor_id=owner, request_id="historical-portal-read")
        page = historical_reader.read_in_transaction(db, actor, node_id="node-a", mode="node")
        assert [item.id for item in page.items] == [current_plans[0].id]
        assert [str(item.report_id) for item in page.historical_results] == [result["id"]]
        assert page.historical_results[0].week == week
        assert len(page.historical_results[0].days) == 7
        assert [str(day.snapshot_id) for day in page.historical_results[0].days] == [
            day["snapshot_id"] for day in result["report"]["days"]
        ]
        day_links = historical_reader.daily_sources_in_transaction(
            db, actor, UUID(result["id"]), node_id="node-a", mode="node"
        )
        assert len(day_links.days) == 7 and all(
            day.storage.daily_summary_available and day.storage.intervals_available
            for day in day_links.days
        )
        assert owner not in day_links.model_dump_json()
        preview = historical_reader.day_retention_preview_in_transaction(
            db, actor, UUID(result["id"]), node_id="node-a", keep_completed_weeks=1
        )
        assert len(preview.days) == 7
        assert all(day.state == "within_retention" for day in preview.days)
        assert all(
            day.interval_body_bytes > 0 and day.summary_body_bytes > 0 for day in preview.days
        )
        assert not preview.deletion_enabled and not preview.dependencies_assessed
        assert set(preview.references) == {day.snapshot_id for day in preview.days}
        assert all(ref.historical_policy_samples == 0 for ref in preview.references.values())
        assert all(ref.legacy_weekly_reports == 0 for ref in preview.references.values())
        from aris.modules.lyra.day_retention_preview import (
            DayRetentionPreviewQuery,
            DayRetentionPreviewService,
            DayRetentionReference,
        )

        sources = tuple(
            DayRetentionReference(
                day=day["day"],
                snapshot_id=day["snapshot_id"],
                expected_snapshot_fingerprint=day["snapshot_fingerprint"],
                expected_rollup_fingerprint=day["rollup_fingerprint"],
            )
            for day in result["report"]["days"]
        )
        request = DayRetentionPreviewQuery(
            node_id="node-a", timezone="America/Vancouver", keep_completed_weeks=1, days=sources
        )
        # Sunday immediately before local Monday must not advance the retention boundary.
        from zoneinfo import ZoneInfo

        monday = datetime.combine(
            week + timedelta(days=21), datetime.min.time(), ZoneInfo("America/Vancouver")
        )
        sunday = monday.astimezone(UTC) - timedelta(minutes=1)
        before = DayRetentionPreviewService(
            schedules.sessions, clock=lambda: sunday
        ).read_in_transaction(db, actor, request)
        after = DayRetentionPreviewService(
            schedules.sessions, clock=lambda: sunday + timedelta(minutes=1)
        ).read_in_transaction(db, actor, request)
        assert after.retain_from == before.retain_from + timedelta(days=7)
        assert all(day.state == "review_required" for day in after.days)
        assert not after.deletion_enabled

    overlapping = definition.model_copy(
        update={"calendar": definition.calendar.model_copy(update={"namespace": "history-overlap"})}
    )
    wrong_calendar = definition.model_copy(
        update={
            "calendar": definition.calendar.model_copy(
                update={"namespace": "history-wrong-zone", "timezone": "America/Vancouver"}
            )
        }
    )
    for invalid in (overlapping, wrong_calendar):
        schedules.select(CONTEXT, invalid)
        bad_reader = CoverageScheduleReader(
            schedules.sessions,
            tuple(plan.id for plan in current_plans),
            historical_plan_ids=(definition.id, invalid.id),
        )
        with schedules.sessions() as db, pytest.raises(DomainError) as ambiguous:
            bad_reader.combined_report_in_transaction(
                db, actor, node_ids=("node-a", "node-b"), week=week
            )
        assert ambiguous.value.code == "CONFLICT"
    event.listen(engine, "before_cursor_execute", only_report)
    payload = {"id": result["id"], "source": "daily_rollups", "node_id": "node-a"}
    try:
        combined = schedules.combined_week((definition,), week)
        assert (
            combined.verified_usage_microseconds == result["report"]["verified_usage_microseconds"]
        )
        original = DailyCoveragePeriodResult.model_validate(result)
        with schedules.sessions() as db:
            actor = ActorContext(actor_id=owner, request_id="historical-portal-read")
            # Merely existing in the database cannot make an unconfigured history visible.
            unconfigured = CoverageScheduleReader(
                schedules.sessions, tuple(plan.id for plan in current_plans)
            )
            with pytest.raises(DomainError) as hidden_history:
                unconfigured.report_in_transaction(
                    db, actor, original.id, node_id="node-a", mode="node"
                )
            assert hidden_history.value.code == "NOT_FOUND"
            with pytest.raises(DomainError) as hidden_links:
                unconfigured.daily_sources_in_transaction(
                    db, actor, original.id, node_id="node-a", mode="node"
                )
            assert hidden_links.value.code == "NOT_FOUND"

        partial = combine_coverage_week(
            week, definition.calendar.timezone, {"node-b": None, "node-a": original}
        )
        assert partial.verified_usage_microseconds == combined.verified_usage_microseconds
        assert partial.total_usage_microseconds is None
        assert partial.nodes[-1].coverage == "missing"
        assert partial.nodes[-1].verified_usage_microseconds is None
        assert partial == combine_coverage_week(
            week, definition.calendar.timezone, {"node-a": original, "node-b": None}
        )
        combined_rows = list(
            csv.DictReader(io.StringIO(combined_week_csv(partial).lstrip("\ufeff")))
        )
        assert len(combined_rows) == 3
        assert combined_rows[0]["scope"] == "lab"
        assert combined_rows[0]["total_usage_microseconds"] == ""
        assert combined_rows[1]["node_report_fingerprint"] == original.fingerprint
        assert combined_rows[2]["coverage"] == "missing"
        assert combined_rows[2]["verified_usage_microseconds"] == ""
        assert all(row["combined_fingerprint"] == partial.fingerprint for row in combined_rows)
        assert all(None not in row and None not in row.values() for row in combined_rows)
        combined_html = combined_week_html(partial)
        assert partial.fingerprint in combined_html
        assert "缺少周报" in combined_html and "总用量 未知" in combined_html
        assert owner not in combined_html and "<script" not in combined_html
        slack = combined_week_slack_preview(partial)
        assert slack["report_fingerprint"] == partial.fingerprint
        assert not slack["notification_delivery"] and "channel" not in slack
        assert "Total GPU use: Unknown" in slack["text"]
        assert "node-b: No saved weekly report" in slack["text"]
        assert owner not in json.dumps(slack) and str(original.id) not in json.dumps(slack)
        assert all(field["type"] == "plain_text" for field in slack["blocks"][2]["fields"])
        with TestClient(app) as client:
            admin = {"Authorization": f"Bearer {token_admin}"}
            regular = {"Authorization": f"Bearer {token_member}"}
            assert client.post("/internal/usage/session", headers=admin).json()[
                "combined_weekly_reports_available"
            ]
            assert not client.post("/internal/usage/session", headers=regular).json()[
                "combined_weekly_reports_available"
            ]
            assert client.post("/internal/usage/session", headers=regular).json()[
                "daily_weekly_reports_available"
            ]
            assert not client.post("/internal/usage/session", headers=regular).json()[
                "recorded_weekly_reports_available"
            ]
            event.remove(engine, "before_cursor_execute", only_report)

            summary_reads = [False]

            def metadata_only(conn, cursor, sql, *args):
                assert not any(
                    table in sql.lower()
                    for table in (
                        "agent_messages",
                        "usage_ledger_entries",
                    )
                )

                for body in ("canonical_snapshot", "canonical_rollup"):
                    if body == "canonical_rollup" and summary_reads[0]:
                        continue
                    if body in sql.lower():
                        assert "pg_column_size(" in sql.lower() or "length(CAST(" in sql

            event.listen(engine, "before_cursor_execute", metadata_only)
            try:
                preview_payload = {
                    **payload,
                    "source": "daily_retention_preview",
                    "mode": "node",
                    "keep_completed_weeks": 1,
                }
                response = client.post(
                    "/internal/usage/weekly/read", headers=admin, json=preview_payload
                )
                assert response.status_code == 200, response.text
                assert len(response.json()["days"]) == 7
                assert not response.json()["deletion_enabled"]
                assert owner not in response.text
                assert (
                    client.post(
                        "/internal/usage/weekly/read", headers=regular, json=preview_payload
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/internal/usage/weekly/read",
                        headers=admin,
                        json={**preview_payload, "keep_completed_weeks": 0},
                    ).status_code
                    == 422
                )
                assert (
                    client.post(
                        "/internal/usage/weekly/read",
                        headers=admin,
                        json={**preview_payload, "mode": "mine"},
                    ).status_code
                    == 422
                )
                assert (
                    client.post(
                        "/internal/usage/weekly/csv", headers=admin, json=preview_payload
                    ).status_code
                    == 422
                )
                summary_reads[0] = True
                usage_payload = {**payload, "source": "daily_usage", "mode": "mine"}
                daily = client.post(
                    "/internal/usage/weekly/read", headers=regular, json=usage_payload
                )
                assert daily.status_code == 200, daily.text
                assert len(daily.json()["days"]) == 7
                assert owner not in daily.text and member not in daily.text
                assert all(
                    day["available"] and day["verified_usage_microseconds"] == 0
                    for day in daily.json()["days"]
                )
                assert "devices" not in daily.json()
                usage_payload["include_gpus"] = True
                personal = client.post(
                    "/internal/usage/weekly/read", headers=regular, json=usage_payload
                )
                assert personal.status_code == 200, personal.text
                assert personal.json()["devices"] == {
                    day["day"]: [] for day in daily.json()["days"]
                }
                assert owner not in personal.text and member not in personal.text
                node_days = client.post(
                    "/internal/usage/weekly/read",
                    headers=admin,
                    json={**usage_payload, "mode": "node"},
                )
                assert node_days.status_code == 200, node_days.text
                assert "gpu_microseconds" not in node_days.text
                for entry in node_days.json()["days"]:
                    cards = node_days.json()["devices"][entry["day"]]
                    assert (
                        sum(card["microseconds"] for card in cards)
                        == entry["verified_usage_microseconds"]
                    )
                    assert all(set(card) == {"index", "microseconds"} for card in cards)
                assert (
                    sum(day["verified_usage_microseconds"] for day in node_days.json()["days"])
                    == result["report"]["verified_usage_microseconds"]
                )
                assert (
                    client.post(
                        "/internal/usage/weekly/read",
                        headers=regular,
                        json={**usage_payload, "mode": "node"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/internal/usage/weekly/read",
                        headers=regular,
                        json={**usage_payload, "owner_id": owner},
                    ).status_code
                    == 422
                )
                exported_days = client.post(
                    "/internal/usage/weekly/csv", headers=regular, json=usage_payload
                )
                assert exported_days.status_code == 200, exported_days.text
                day_rows = list(csv.DictReader(io.StringIO(exported_days.text.lstrip("\ufeff"))))
                assert len(day_rows) == 7 and all(
                    row["resident_microseconds"] == "0" for row in day_rows
                )
                assert owner not in exported_days.text and member not in exported_days.text
                assert (
                    client.post(
                        "/internal/usage/weekly/report", headers=regular, json=usage_payload
                    ).status_code
                    == 422
                )
                assert (
                    client.post(
                        "/internal/usage/weekly/csv",
                        headers=regular,
                        json={**usage_payload, "mode": "node"},
                    ).status_code
                    == 403
                )

                from unittest.mock import patch

                from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository

                with patch.object(DailyUsageRollupRepository, "get", return_value={}):
                    missing_days = client.post(
                        "/internal/usage/weekly/read", headers=regular, json=usage_payload
                    )
                    assert missing_days.status_code == 200
                    missing_csv = client.post(
                        "/internal/usage/weekly/csv", headers=regular, json=usage_payload
                    )
                    assert missing_csv.status_code == 200
                    missing_rows = list(
                        csv.DictReader(io.StringIO(missing_csv.text.lstrip("\ufeff")))
                    )
                    assert all(
                        row["available"] == "false" and row["resident_microseconds"] == ""
                        for row in missing_rows
                    )
                    assert all(
                        not day["available"]
                        and day["verified_usage_microseconds"] is None
                        and day["coverage"] == "missing"
                        for day in missing_days.json()["days"]
                    )
                summary_reads[0] = False
                links_payload = {**payload, "source": "daily_sources", "mode": "mine"}
                links_response = client.post(
                    "/internal/usage/weekly/read", headers=regular, json=links_payload
                )
                assert links_response.status_code == 200, links_response.text
                assert len(links_response.json()["days"]) == 7 and owner not in links_response.text
                assert (
                    client.post(
                        "/internal/usage/weekly/read",
                        headers=regular,
                        json={**links_payload, "mode": "node"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/internal/usage/weekly/read",
                        headers=regular,
                        json={**links_payload, "owner_id": owner},
                    ).status_code
                    == 422
                )
                assert (
                    client.post(
                        "/internal/usage/weekly/csv", headers=regular, json=links_payload
                    ).status_code
                    == 422
                )
            finally:
                event.remove(engine, "before_cursor_execute", metadata_only)
                event.listen(engine, "before_cursor_execute", only_report)
            directory_input = {
                "source": "daily_rollups",
                "node_id": "node-a",
                "mode": "node",
                "limit": 1,
                "window": {
                    "kind": "calendar",
                    "start_date": week.isoformat(),
                    "end_date": (week + timedelta(days=6)).isoformat(),
                    "timezone": definition.calendar.timezone,
                },
            }
            directory_page = client.post(
                "/internal/usage/weekly/query", headers=admin, json=directory_input
            )
            assert directory_page.status_code == 200, directory_page.text
            entry = directory_page.json()["items"][0]
            assert entry["id"] == result["id"] and entry["recorded_microseconds"] > 0
            assert directory_page.json()["next_cursor"] is None
            own_page = client.post(
                "/internal/usage/weekly/query",
                headers=regular,
                json={**directory_input, "mode": "mine"},
            )
            assert (
                own_page.status_code == 200
                and own_page.json()["items"][0]["recorded_microseconds"] == 0
            )
            assert owner not in own_page.text
            after = client.post(
                "/internal/usage/weekly/query",
                headers=admin,
                json={**directory_input, "before": {"week": week.isoformat(), "id": entry["id"]}},
            )
            assert after.status_code == 200 and after.json()["items"] == []
            assert (
                client.post(
                    "/internal/usage/weekly/query", headers=regular, json=directory_input
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/internal/usage/weekly/query",
                    headers=admin,
                    json={
                        **directory_input,
                        "before": {"created_at": result["created_at"], "id": entry["id"]},
                    },
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/internal/usage/weekly/query",
                    headers=regular,
                    json={**directory_input, "mode": "mine", "owner_id": owner},
                ).status_code
                == 422
            )
            detail = client.post(
                "/internal/usage/weekly/read",
                headers=admin,
                json={**payload, "mode": "node", "include_labels": True},
            )
            assert detail.status_code == 200 and str(owner) in detail.json()["labels"]
            own_detail = client.post(
                "/internal/usage/weekly/read",
                headers=regular,
                json={**payload, "mode": "mine", "include_labels": True},
            )
            assert (
                own_detail.status_code == 200
                and own_detail.json()["labels"] == {}
                and owner not in own_detail.text
            )
            combined_input = {"source": "combined_daily_rollups", "week": week.isoformat()}
            for route in ("read", "report", "csv"):
                path = "/internal/usage/weekly/" + route
                visible = client.post(path, headers=admin, json={**payload, "mode": "node"})
                hidden = client.post(path, headers=regular, json={**payload, "mode": "mine"})
                denied = client.post(path, headers=regular, json={**payload, "mode": "node"})
                assert visible.status_code == hidden.status_code == 200
                assert "no-store" in hidden.headers["cache-control"]
                assert denied.status_code == 403
                assert owner not in hidden.text
                if route == "read":
                    assert visible.json()["verified_usage_microseconds"] > 0
                    assert (
                        visible.json()["verified_session_microseconds"]
                        == sessions["verified_session_microseconds"]
                    )
                    assert hidden.json()["durations"] == []
                    assert hidden.json()["verified_session_microseconds"] == 0
                    assert hidden.json()["total_usage_microseconds"] is None
                    assert len(hidden.json()["days"]) == 7
                elif route == "report":
                    assert "GPU 用量周报" in visible.text
                    assert "已核实会话占用" in visible.text
                else:
                    rows = list(csv.DictReader(io.StringIO(visible.content.decode("utf-8-sig"))))
                    assert any(row["owner_id"] == owner for row in rows)
                    assert all(None not in row and None not in row.values() for row in rows)
                requested = {**combined_input, "expected_fingerprint": partial.fingerprint}
                combined_visible = client.post(path, headers=admin, json=requested)
                assert combined_visible.status_code == 200, combined_visible.text
                assert "no-store" in combined_visible.headers["cache-control"]
                assert client.post(path, headers=regular, json=requested).status_code == 403
                if route == "read":
                    assert combined_visible.json() == partial.model_dump(mode="json")
                else:
                    assert combined_visible.text == (
                        combined_html if route == "report" else combined_week_csv(partial)
                    )
                    assert (
                        client.post(
                            path,
                            headers=admin,
                            json={**requested, "expected_fingerprint": "0" * 64},
                        ).status_code
                        == 409
                    )
            no_reports = client.post(
                "/internal/usage/weekly/read",
                headers=admin,
                json={**combined_input, "week": (week - timedelta(days=7)).isoformat()},
            ).json()
            assert len(no_reports["nodes"]) == 2
            assert all(
                node["coverage"] == "missing" and node["verified_usage_microseconds"] is None
                for node in no_reports["nodes"]
            )
            assert (
                client.post(
                    "/internal/usage/weekly/read",
                    headers=admin,
                    json={**combined_input, "week": (week + timedelta(days=1)).isoformat()},
                ).status_code
                == 422
            )
            with schedules.sessions.begin() as db:
                db.execute(delete(RoleBinding).where(RoleBinding.id == second_grant))
            assert (
                client.post(
                    "/internal/usage/weekly/read", headers=admin, json=combined_input
                ).status_code
                == 403
            )
        with schedules.sessions.begin() as db:
            db.execute(
                delete(RolePermission).where(
                    RolePermission.permission_id.in_(
                        select(Permission.id).where(Permission.name == "usage.read_all")
                    )
                )
            )
        with pytest.raises(DomainError) as refused:
            schedules.combined_week((definition,), week)
        assert refused.value.code == "PERMISSION_DENIED"
        with pytest.raises(DomainError) as refused_timeline:
            schedules.saved_day_timeline(definition, day)
        assert refused_timeline.value.code == "PERMISSION_DENIED"
    finally:
        event.remove(engine, "before_cursor_execute", only_report)

    with TestClient(app) as client:
        day = page.historical_results[0].days[0]
        selection = {"node_id": "node-a", "id": str(day.snapshot_id), "mode": "mine"}
        own_day = client.post("/internal/usage/snapshots/read", headers=regular, json=selection)
        assert own_day.status_code == 200, own_day.text
        assert own_day.json()["view"]["detail_scope"] == "mine"
        assert owner not in own_day.text
        denied_day = client.post(
            "/internal/usage/snapshots/read", headers=regular, json={**selection, "mode": "node"}
        )
        assert denied_day.status_code == 403


def test_day_revision_uses_distinct_saved_rollup_and_preserves_published_week(
    partition_recording, settings
):
    schedules, config, legacy, _, graph = setup(partition_recording, settings)
    definition = CoverageScheduleDefinition.model_validate(
        {**legacy.model_dump(mode="json"), "daily_rollups": True}
    )
    config = config.model_copy(update={"plans": (definition,)})
    for _ in range(64):
        outcome = run_tick(config, schedules, clock=schedules.clock)
        assert not outcome["needs_attention"]
        if outcome["plans"][0]["state"] == "daily_report_saved":
            break
    else:
        pytest.fail("Original daily report was not published")

    week = definition.calendar.first_week
    old = schedules.verify_daily_week(CONTEXT, definition, week)
    old_review = schedules.evidence_review(definition, week)
    day = week
    evening = old.report.start_at + timedelta(hours=19)
    with schedules.sessions() as db:
        last = db.scalar(select(func.max(AgentMessage.seq)))
    client = partition_recording[2][4]
    for offset in range(4):
        sample = resource_batch(
            seq=last + offset + 1, observed_at=evening + timedelta(seconds=15 * offset)
        )
        if offset < 3:
            ownership(sample, [owner(username="linux-user")])
        else:
            sample["resources"]["compute"].update(reported_processes=0, gpus=[])
        assert put(client, sample).status_code == 200
    partition_recording[4]["now"] = max(
        partition_recording[4]["now"], datetime.now(UTC)
    ) + timedelta(seconds=1)
    for _ in range(8):
        assert not graph.run_once()["failures"]
    held = preview_week_retention(schedules, definition, week)
    assert "packets_outside_daily_freeze" in held.blockers
    request = uuid4()
    paused = CoverageScheduleService(schedules.sessions, clock=schedules.clock)

    def prepare(service):
        return prepare_day_revision(
            service,
            definition,
            day,
            request,
            prefix_proofs_per_tick=8,
            transaction_timeout_ms=30000,
        )

    def verify(fingerprint, *, record=False, service=paused):
        return verify_day_revision(
            service,
            definition,
            day,
            request,
            expected_fingerprint=fingerprint,
            transaction_timeout_ms=30000,
            record=record,
        )

    with pytest.raises(DomainError) as error:
        prepare(paused)
    assert error.value.code == "WEEKLY_COVERAGE_NOT_CONFIGURED"
    with pytest.raises(DomainError) as missing:
        verify("0" * 64)
    assert missing.value.code == "NOT_FOUND"
    for _ in range(24):
        candidate = prepare(schedules)
        assert not candidate["published"]
        if candidate["state"] == "revision_ready":
            break
    else:
        pytest.fail("Replacement daily rollup was not saved")
    proposed = candidate["candidate"]
    assert candidate["official_report_fingerprint"] == old.fingerprint
    assert proposed["fingerprint"] != old.report.fingerprint
    assert candidate["comparison"]["verified_usage_microseconds_delta"] == 30_000_000
    assert [
        source["day"]
        for source, official_day in zip(proposed["days"], old.report.days, strict=True)
        if source["snapshot_id"] != str(official_day.snapshot_id)
    ] == [day.isoformat()]
    assert prepare(paused) == candidate
    with pytest.raises(DomainError) as mismatch:
        verify("0" * 64)
    assert mismatch.value.code == "CONFLICT"
    checked = verify(proposed["fingerprint"])
    assert checked["state"] == "revision_verified" and not checked["published"]
    assert checked["candidate_fingerprint"] == proposed["fingerprint"]
    assert checked["rollup_fingerprint"] == proposed["days"][0]["rollup_fingerprint"]
    assert checked["other_days_pending"] == [
        value.isoformat() for value in old_review.pending_days if value != day
    ]
    assert checked["saved_verification_fingerprint"] is None
    with pytest.raises(DomainError) as no_saved_result:
        paused.read_verified_revision(definition, day, request)
    assert no_saved_result.value.code == "NOT_FOUND"
    with pytest.raises(DomainError) as disabled:
        verify(proposed["fingerprint"], record=True)
    assert disabled.value.code == "WEEKLY_COVERAGE_NOT_CONFIGURED"
    saved = verify(proposed["fingerprint"], record=True, service=schedules)
    saved_fingerprint = saved["saved_verification_fingerprint"]
    assert saved_fingerprint and not saved["published"]
    original_receipt = paused.read_verified_revision(definition, day, request)
    assert original_receipt.fingerprint == saved_fingerprint
    assert original_receipt.candidate.model_dump(mode="json") == proposed
    assert verify(proposed["fingerprint"], record=True, service=schedules) == saved
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        db.execute(update(VerifiedDailyCoverageRevisionRow).values(fingerprint="f" * 64))
    assert (
        put(
            client,
            resource_batch(seq=last + 5, observed_at=evening + timedelta(minutes=2)),
        ).status_code
        == 200
    )
    with pytest.raises(DomainError) as stale:
        verify(proposed["fingerprint"])
    assert stale.value.code == "CONFLICT"
    assert stale.value.message == "Prepared reporting evidence changed"
    assert paused.read_verified_revision(definition, day, request) == original_receipt
    assert schedules.verify_daily_week(CONTEXT, definition, week) == old
    assert schedules.evidence_review(definition, week) == old_review


def test_snapshot_saved_before_cursor_failure_is_recovered_atomically_and_retained(
    partition_recording, settings, monkeypatch
):
    schedules, config, definition, _, _ = setup(partition_recording, settings)
    original = CoverageScheduleRepository.complete

    def fail_after_link(self, *args):
        original(self, *args)
        self.session.flush()
        raise DomainError("DEPENDENCY_UNAVAILABLE", "synthetic failure after result link", 503)

    with monkeypatch.context() as patch:
        patch.setattr(CoverageScheduleRepository, "complete", fail_after_link)
        for _ in range(12):
            step = run_tick(config, schedules, clock=schedules.clock)
            if step["needs_attention"]:
                break
        assert step["plans"][0]["error_code"] == "DEPENDENCY_UNAVAILABLE"
    assert (
        schedules.select(CONTEXT, definition, status_only=True).next_week
        == definition.calendar.first_week
    )
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(CoveragePeriodResultRow)) == 0
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM domain_events "
                    "WHERE event_type='weekly_coverage.snapshot_saved'"
                )
            )
            == 0
        )
    result = drain(schedules, config)
    for statement in (
        update(CoveragePeriodResultRow).values(fingerprint="f" * 64),
        delete(CoveragePeriodResultRow),
        update(CoverageScheduleRow).values(fingerprint="f" * 64),
        delete(CoverageScheduleRow),
    ):
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.execute(statement)
    with pytest.raises(RuntimeError, match="history prevents downgrade"):
        command.downgrade(Config("alembic.ini"), "0042")
    assert (
        str(schedules.select(CONTEXT, definition, status_only=True).last_result_id) == result["id"]
    )


def test_same_schedule_changed_inputs_skipped_period_and_current_revocation_are_rejected(
    partition_recording, settings
):
    schedules, config, definition, clock, _ = setup(partition_recording, settings)
    schedules.select(CONTEXT, definition)
    changed = definition.model_copy(
        update={"calendar": definition.calendar.model_copy(update={"timezone": "Europe/London"})}
    )
    assert changed.id == definition.id
    with pytest.raises(DomainError, match="different input"):
        schedules.select(CONTEXT, changed)
    clock["now"] = datetime(2026, 12, 7, 1, tzinfo=UTC)
    with pytest.raises(DomainError, match="cannot skip"):
        schedules.complete(
            CONTEXT,
            definition,
            date(2026, 11, 23),
            finite(schedules, definition, date(2026, 11, 23)).service,
        )
    with schedules.sessions.begin() as db:
        db.execute(
            delete(RoleBinding).where(RoleBinding.user_id == str(definition.calendar.owner_id))
        )
    value = run_tick(config, schedules, clock=schedules.clock)
    assert value["needs_attention"] and value["plans"][0]["error_code"] == "PERMISSION_DENIED"
    with schedules.sessions() as db:
        assert db.scalar(select(CoverageScheduleRow.next_week)) == date(2026, 11, 16)
        assert db.scalar(select(func.count()).select_from(CoveragePeriodResultRow)) == 0


def test_uncaught_source_waits_before_admission_then_resumes_the_same_week(
    partition_recording, settings
):
    schedules, config, definition, _, graph = setup(partition_recording, settings)
    assert beat(partition_recording[2][4], heartbeat(seq=25)).status_code == 200
    for _ in range(4):
        step = run_tick(config, schedules, clock=schedules.clock)
        if step["plans"][0]["state"] == "waiting":
            break
    assert step["plans"][0]["state"] == "waiting" and not step["needs_attention"]
    assert schedules.select(CONTEXT, definition, status_only=True).next_week == date(2026, 11, 16)
    partition_recording[4]["now"] = max(
        partition_recording[4]["now"], datetime.now(UTC)
    ) + timedelta(seconds=1)
    for _ in range(3):
        assert not graph.run_once()["failures"]
    assert drain(schedules, config)["coverage"] == "partial"


def test_postgres_duplicate_completion_is_one_result_and_public_evidence_is_read_only(
    partition_recording, settings
):
    schedules, _, definition, _, _ = setup(partition_recording, settings)
    if schedules.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL coordinator locking and READ ONLY")
    schedules.select(CONTEXT, definition)
    graph = finite(schedules, definition, definition.calendar.first_week)
    for _ in range(12):
        if graph.run_once()["state"] == "finished":
            break
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: schedules.complete(
                    CONTEXT, definition, definition.calendar.first_week, graph.service
                ),
                range(2),
            )
        )
    assert results[0] == results[1]
    target = weekly_coverage_target(
        definition.calendar,
        weekly_report_period(definition.calendar, definition.calendar.first_week),
        definition.configuration,
        now=schedules._now(),
    )
    with schedules.sessions() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        assert (
            graph.service.completed_in_transaction(db, target).request.id == results[0].snapshot_id
        )
        assert db.scalar(select(func.count()).select_from(CoveragePeriodResultRow)) == 1
        assert db.scalar(select(CoverageScheduleRow.revision)) == 2


def test_empty_report_migrations_roundtrip_and_metadata_drift(database_url, monkeypatch):
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0042")
    command.upgrade(cfg, "head")
    command.check(cfg)
    command.downgrade(cfg, "0042")
    command.upgrade(cfg, "head")
    command.check(cfg)


def test_configured_status_tracks_due_dates_saved_quality_and_personal_scope_without_writing(
    on_time_weekly_recording, settings
):
    schedules, config, definition, clock, _ = setup(on_time_weekly_recording, settings)
    actor = ActorContext(actor_id=definition.calendar.owner_id, request_id="fixture-status")
    schedules.select(CONTEXT, definition)
    personal = definition.model_copy(
        update={"calendar": definition.calendar.model_copy(update={"report_type": "usage.mine"})}
    )
    schedules.select(CONTEXT, personal)
    other = UUID(on_time_weekly_recording[2][2][2][4][1])
    with schedules.sessions.begin() as db:
        role = db.scalar(
            select(Role.id)
            .join(RoleBinding, RoleBinding.role_id == Role.id)
            .where(
                RoleBinding.user_id == str(actor.actor_id),
                Role.name.like("fixture-ledger-reader-%"),
            )
        )
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(other),
                role_id=role,
                scope_type="node",
                scope_id="node-a",
            )
        )
    other_plan = personal.model_copy(
        update={"calendar": personal.calendar.model_copy(update={"owner_id": other})}
    )
    schedules.select(CONTEXT, other_plan)
    reader = CoverageScheduleReader(
        schedules.sessions,
        (definition.id, personal.id, other_plan.id, uuid4()),
        clock=schedules.clock,
    )

    def read(mode):
        with schedules.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION READ ONLY"))
            return reader.read_in_transaction(db, actor, node_id="node-a", mode=mode)

    assert [item.id for item in read("mine").items] == [personal.id]
    reader.include_node_for_personal = True
    assert {item.id for item in read("mine").items} == {definition.id, personal.id}
    assert other_plan.id not in {item.id for item in read("mine").items}
    assert [item.id for item in read("node").items] == [definition.id]
    assert read("node").items[0].state == "delayed"
    saved = drain(schedules, config)
    item = read("node").items[0]
    assert item.state == "scheduled" and item.next_week == date(2026, 11, 23)
    assert str(item.last_result.snapshot_id) == saved["snapshot_id"]
    assert item.last_result.coverage == "partial" and item.worker_health == "not_assessed"
    clock["now"] = item.next_due_at + timedelta(minutes=1)
    assert read("node").items[0].state == "pending"
    clock["now"] += timedelta(minutes=30)
    assert read("node").items[0].state == "delayed"
    raw = item.model_dump_json()
    assert "configuration" not in raw and "agent_id" not in raw and "owner_id" not in raw
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(CoverageScheduleRow)) == 3
        assert db.scalar(select(func.count()).select_from(CoveragePeriodResultRow)) == 1
    with schedules.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(actor.actor_id)))
    with pytest.raises(DomainError) as rejected:
        read("mine")
    assert rejected.value.code == "PERMISSION_DENIED"


@pytest.mark.parametrize("recover", [True, False])
def test_node_gate_yields_are_bounded_and_keep_prior_failures(
    partition_recording, settings, monkeypatch, recover
):
    import aris.apps.ops.weekly_coverage as operator
    from aris.modules.lyra.coverage_fragment_service import FragmentLedgerBusy

    schedules, config, original, clock, _ = setup(partition_recording, settings)
    plan = original.model_copy(update={"daily_rollups": True})
    config = config.model_copy(update={"plans": (plan,), "poll_seconds": 60})
    external_stop = Event()
    delays, logs = [], []
    actions = iter(["other", "gate", "gate"] + (["future"] if recover else ["gate", "gate"]))

    def step(*args, **kwargs):
        assert kwargs["wait_for_stream"]
        action = next(actions)
        if action == "other":
            raise DomainError("RETRYABLE_DATABASE_ERROR", "unrelated cancellation", 503)
        if action == "gate":
            raise FragmentLedgerBusy()
        return {"state": "future_day", "due_at": (clock["now"] + timedelta(hours=12)).isoformat()}

    class Wait(operator.Condition):
        def wait_for(self, predicate, timeout=None):
            if predicate():
                return True
            delays.append(timeout)
            if timeout == 43200:
                external_stop.set()
            return predicate()

    class Producer:
        def run(self, stopping, emit):
            pass

        def notify(self):
            pass

    monkeypatch.setattr(operator, "daily_coverage_step", step)
    monkeypatch.setattr(operator, "Condition", Wait)
    rc = run_periodic(
        config,
        schedules,
        external_stop.is_set,
        logs.append,
        current_coverage=Producer(),
        consolidation_sources=frozenset({(plan.configuration.fingerprint, plan.calendar.timezone)}),
    )
    assert rc == int(not recover)
    assert delays == [60, 5, 5, 43200 if recover else 60]
    assert "retry_reason" not in logs[0]["plans"][0]
    for attempt in (1, 2):
        result = logs[attempt]
        item = result["plans"][0]
        assert not result["needs_attention"] and not result["made_progress"]
        assert item["state"] == "waiting_ledger" and item["yield_attempt"] == attempt
        assert item["retry_reason"] == "FRAGMENT_LEDGER_BUSY"
    if recover:
        assert logs[-1]["plans"][0]["state"] == "future_day"
    else:
        assert logs[-1]["state"] == "plan_retry_paused"
        assert logs[-1]["consecutive_failures"] == 3
    assert next(actions, None) is None
