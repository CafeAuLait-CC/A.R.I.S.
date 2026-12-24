"""Composition for a small host. One model executor, distinct worker transactions."""

from pathlib import Path

from aris.apps.composition.lyra import LyraRuntimeConfig
from aris.apps.composition.m2 import M2RuntimeConfig
from aris.apps.ops import identity_ui, member_ui, weekly_coverage
from aris.apps.ops.service_group import Loop
from aris.apps.worker.lyra import run_lyra_worker
from aris.apps.worker.main import run_m2_worker
from aris.core.config import Settings
from aris.interfaces.members.live import ControlPreview
from aris.interfaces.slack.config import SlackSettings


def interaction_loops(
    settings: Settings,
    slack: SlackSettings,
    reservations: M2RuntimeConfig,
    *,
    portal: Path,
    port: int,
    control_origin: str,
) -> dict[str, Loop]:
    # The authenticated Slack bridge and browser share the model vault's single owner.
    source = ControlPreview(control_origin, settings.read_token)
    return {
        "portal": lambda ctx: member_ui.main(
            ["--config", str(portal), "--port", str(port)], context=ctx, control=source
        ),
        "home": lambda ctx: run_m2_worker(settings, slack, reservations, "home", context=ctx),
    }


def command_loops(
    settings: Settings,
    slack: SlackSettings,
    reservations: M2RuntimeConfig,
    *,
    portal: Path,
    identity: Path,
    identity_slack: Path,
    mapping: Path,
) -> dict[str, Loop]:
    # Keep command scopes and queue ownership separate, even when the process is shared.
    return {
        "identity": lambda ctx: identity_ui.main(
            [
                "--settings",
                str(identity),
                "--slack-settings",
                str(identity_slack),
                "--m2-config",
                str(mapping),
                "--worker",
            ],
            context=ctx,
        ),
        "portal": lambda ctx: member_ui.main(["--config", str(portal), "--worker"], context=ctx),
        "reservations": lambda ctx: run_m2_worker(
            settings, slack, reservations, "commands", context=ctx
        ),
        "events": lambda ctx: run_m2_worker(settings, slack, reservations, "events", context=ctx),
    }


def accounting_loops(
    settings: Settings, recording: LyraRuntimeConfig, *, weekly: Path, coverage: Path
) -> dict[str, Loop]:
    return {
        "recording": lambda ctx: run_lyra_worker(
            recording, settings=settings, coverage_hints=True, context=ctx
        ),
        "reporting": lambda ctx: weekly_coverage.main(
            ["--config", str(weekly), "--current-coverage-config", str(coverage), "--run"],
            context=ctx,
        ),
    }
