"""Inspect events, process Home jobs, or run an explicitly configured M2 worker."""

import argparse
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from aris.apps.composition.lyra import load_lyra_config
from aris.apps.composition.lyra_coverage import load_lyra_coverage_config
from aris.apps.composition.lyra_prefix import load_lyra_prefix_config
from aris.apps.composition.m2 import (
    M2RuntimeConfig,
    WorkerMode,
    build_m2_components,
    load_m2_config,
)
from aris.apps.ops.service_group import ServiceContext
from aris.apps.worker.lyra import run_lyra_worker
from aris.apps.worker.lyra_coverage import run_lyra_coverage_worker
from aris.apps.worker.lyra_prefix import run_lyra_prefix_worker
from aris.core.config import Settings
from aris.core.db import build_engine, check_database, session_factory
from aris.core.db_wakeup import DatabaseWorkListener
from aris.core.events import OutboxEntry
from aris.interfaces.slack.client import SlackClient
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.dispatch import SlackDispatcher
from aris.interfaces.slack.repo import HOME_CHANNEL, HOME_HINT
from aris.modules.vega.service import VegaService


@contextmanager
def home_work_signal(database_url: str | None) -> Iterator[Event]:
    """Wake on committed Home jobs and rescan on connection recovery."""
    wake = Event()
    if not database_url or make_url(database_url).drivername != "postgresql+psycopg":
        yield wake
        return
    stop = Event()
    listener = DatabaseWorkListener(database_url, HOME_CHANNEL, frozenset({HOME_HINT}), wake.set)
    thread = Thread(
        target=listener.run,
        args=(stop.is_set, lambda event: print(json.dumps(event), flush=True)),
        name="slack-home-wakeup",
        daemon=True,
    )
    thread.start()
    try:
        yield wake
    finally:
        stop.set()
        thread.join(timeout=6)


def run_slack_worker(settings: Settings, slack: SlackSettings, once: bool = False) -> None:
    if not slack.configured:
        raise RuntimeError("Slack worker requires configured credentials and workspace")
    engine = build_engine(settings.database_url)
    sessions = session_factory(engine)
    dispatcher = SlackDispatcher(
        sessions, slack, VegaService(sessions, settings), SlackClient(slack)
    )
    try:
        check_database(engine)
        active = not once
        with home_work_signal(settings.database_url if active else None) as wake:
            while True:
                wake.clear()
                try:
                    result = dispatcher.run_once()
                    print(json.dumps({"mode": "slack_jobs", **result.model_dump()}), flush=True)
                    if active and result.outcome == "delivered":
                        continue
                except Exception as exc:
                    print(
                        json.dumps({"mode": "slack_jobs", "error_type": type(exc).__name__}),
                        flush=True,
                    )
                    if once:
                        raise SystemExit(1) from None
                if once:
                    return
                wake.wait(5)
    finally:
        engine.dispose()


def run_m2_worker(
    settings: Settings,
    slack: SlackSettings,
    config: M2RuntimeConfig,
    mode: WorkerMode,
    once: bool = False,
    *,
    context: ServiceContext | None = None,
) -> None:
    engine = build_engine(settings.database_url)
    try:
        check_database(engine)
        components = build_m2_components(session_factory(engine), settings, slack, config)
        active = not once and mode == "home"
        with home_work_signal(settings.database_url if active else None) as wake:
            if context:
                context.ready.set()
            while context is None or not context.stop.is_set():
                wake.clear()
                try:
                    report = components.run_once(mode)
                    print(json.dumps(report), flush=True)
                    home = report.get("home")
                    if active and isinstance(home, dict) and home.get("outcome") == "delivered":
                        continue
                except Exception as error:
                    print(
                        json.dumps({"mode": "m2-" + mode, "error_type": type(error).__name__}),
                        flush=True,
                    )
                    if once:
                        raise SystemExit(1) from None
                if once:
                    return
                if context and not active:
                    context.stop.wait(5)
                else:
                    wake.wait(5)
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Inspect events, or select an explicit Slack, M2 or Lyra worker"
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--lyra-config", type=Path, help="Private opt-in Lyra recording configuration"
    )
    parser.add_argument("--m2-config", type=Path)
    parser.add_argument(
        "--lyra-prefix-config", type=Path, help="Private opt-in finite source-prefix maintenance"
    )
    parser.add_argument(
        "--prefix-status",
        action="store_true",
        help="Read the source-prefix boundary without advancing",
    )
    parser.add_argument(
        "--lyra-coverage-config", type=Path, help="Private opt-in single-window Lyra coverage build"
    )
    parser.add_argument(
        "--coverage-status",
        action="store_true",
        help="Inspect the selected coverage build without advancing it",
    )
    parser.add_argument("--m2-mode", choices=["commands", "events", "notifications", "home", "all"])
    parser.add_argument(
        "--slack", action="store_true", help="Run durable Slack Home publishing jobs"
    )
    args = parser.parse_args()
    if args.prefix_status and args.lyra_prefix_config is None:
        parser.error("--prefix-status requires --lyra-prefix-config")
    if args.lyra_prefix_config is not None:
        if (
            args.lyra_config is not None
            or args.lyra_coverage_config is not None
            or args.coverage_status
            or args.slack
            or args.m2_config is not None
            or args.m2_mode is not None
        ):
            parser.error("--lyra-prefix-config selects a separate worker")
        try:
            prefix = load_lyra_prefix_config(args.lyra_prefix_config)
        except (ValueError, OSError):
            parser.error("Prefix configuration must be a valid private regular JSON file")
        run_lyra_prefix_worker(prefix, args.once, status_only=args.prefix_status)
        return
    if args.coverage_status and args.lyra_coverage_config is None:
        parser.error("--coverage-status requires --lyra-coverage-config")
    if args.lyra_coverage_config is not None:
        if (
            args.lyra_config is not None
            or args.slack
            or args.m2_config is not None
            or args.m2_mode is not None
        ):
            parser.error("--lyra-coverage-config selects a separate worker")
        try:
            coverage = load_lyra_coverage_config(args.lyra_coverage_config)
        except (ValueError, OSError):
            parser.error("Coverage configuration must be a valid private regular JSON file")
        run_lyra_coverage_worker(coverage, args.once, status_only=args.coverage_status)
        return
    if args.lyra_config is not None and (
        args.slack or args.m2_config is not None or args.m2_mode is not None
    ):
        parser.error("--lyra-config cannot be combined with --slack or M2 worker arguments")
    if args.lyra_config is not None:
        try:
            lyra = load_lyra_config(args.lyra_config)
        except (ValueError, OSError):
            parser.error("Lyra configuration must be a valid private regular JSON file")
        run_lyra_worker(lyra, args.once)
        return
    if (args.m2_config is None) != (args.m2_mode is None):
        parser.error("--m2-config and --m2-mode must be provided together")
    if args.m2_config is not None:
        if args.slack:
            parser.error("--slack and --m2-mode select different workers")
        run_m2_worker(
            Settings(), SlackSettings(), load_m2_config(args.m2_config), args.m2_mode, args.once
        )
        return
    if args.slack:
        run_slack_worker(Settings(), SlackSettings(), args.once)
        return
    engine = build_engine(Settings().database_url)
    sessions = session_factory(engine)
    try:
        while True:
            check_database(engine)
            with sessions() as session:
                pending = session.scalar(
                    select(func.count())
                    .select_from(OutboxEntry)
                    .where(OutboxEntry.published_at.is_(None))
                )
            print(
                json.dumps(
                    {"mode": "inspect_only", "pending_events": pending, "dispatch_enabled": False}
                ),
                flush=True,
            )
            if args.once:
                return
            time.sleep(30)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
