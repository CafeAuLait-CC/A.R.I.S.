"""Private, persistent configuration for the standalone Collector executable."""

import argparse
import getpass
import io
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Literal, Self

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from aris.apps.agent.config import AgentSettings
from aris.apps.agent.main import main as collector_main
from aris.apps.agent.spool_status import inspect_spool
from aris.apps.agent.version import COLLECTOR_VERSION

MAX_CONFIG_BYTES = 65536


class FileSettings(AgentSettings):
    """A saved identity must never be silently overridden by the shell or CWD."""

    model_config = SettingsConfigDict(extra="forbid", hide_input_in_errors=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)

    @model_validator(mode="after")
    def absolute_state(self) -> Self:
        if not self.spool_path.is_absolute():
            raise ValueError("standalone state path must be absolute")
        return self


class SavedConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    format_version: Literal[1] = 1
    settings: FileSettings


def default_paths() -> tuple[Path, Path]:
    if os.geteuid() == 0:
        return Path("/etc/aris-vega/config.json"), Path("/var/lib/aris-vega/spool.sqlite3")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    state_home = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
    if not config_home.is_absolute() or not state_home.is_absolute():
        raise ValueError("XDG configuration and state directories must be absolute")
    return config_home / "aris-vega/config.json", state_home / "aris-vega/spool.sqlite3"


def _private_text(path: Path, *, legacy: bool = False) -> str:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o077
            or (info.st_uid != os.geteuid() and not (legacy and os.geteuid() == 0))
        ):
            raise PermissionError("configuration requires a private regular file")
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError("configuration exceeds size limit")
    return raw.decode("utf-8")


def load_config(path: Path) -> FileSettings:
    return SavedConfig.model_validate_json(_private_text(path)).settings


def validate_spool(settings: FileSettings, *, require_existing: bool = False) -> None:
    path = settings.spool_path
    if path.is_symlink():
        raise ValueError("spool must not be a symlink")
    if not path.exists():
        if require_existing:
            raise ValueError("existing Collector spool is required for migration")
        return
    result = inspect_spool(
        path,
        settings.id,
        settings.node_id,
        max_batches=settings.max_buffered_batches,
        max_heartbeats=settings.max_buffered_heartbeats,
        interval_seconds=settings.interval_seconds,
    )
    if result["status"] != "ok":
        raise ValueError("existing spool identity or contents could not be verified")


def save_config(path: Path, settings: FileSettings, *, previous: str | None = None) -> None:
    validate_spool(settings)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise PermissionError("configuration directory must be owned by this user with mode 0700")
    if path.is_symlink():
        raise PermissionError("configuration must not be a symlink")
    if previous is not None:
        if _private_text(path) != previous:
            raise ValueError("configuration changed; run configuration again")
        old = SavedConfig.model_validate_json(previous).settings
        if (old.id, old.node_id, old.spool_path) != (
            settings.id,
            settings.node_id,
            settings.spool_path,
        ):
            raise ValueError("reconfiguration must preserve identity and spool")
    data = settings.model_dump(mode="json")
    data["token"] = settings.token.get_secret_value()
    body = json.dumps({"format_version": 1, "settings": data}, indent=2) + "\n"
    if len(body.encode()) > MAX_CONFIG_BYTES:
        raise ValueError("configuration exceeds size limit")
    fd, temporary = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    temp = Path(temporary)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        if previous is None:
            # Never overwrite an existing identity during first-time setup.
            os.link(temp, path)
        else:
            os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temp.unlink(missing_ok=True)


def import_environment(source: Path) -> FileSettings:
    values = dotenv_values(
        stream=io.StringIO(_private_text(source, legacy=True)), interpolate=False
    )
    names = {"ARIS_AGENT_" + name.upper(): name for name in FileSettings.model_fields}
    selected: dict[str, object] = {}
    for key, value in values.items():
        if key.startswith("ARIS_AGENT_"):
            if key not in names or value is None:
                raise ValueError("unsupported or empty legacy setting")
            selected[names[key]] = value
    if "spool_path" not in selected:
        raise ValueError("migration requires an explicit existing spool path")
    spool = Path(str(selected["spool_path"])).expanduser()
    selected["spool_path"] = spool if spool.is_absolute() else (source.parent / spool).resolve()
    settings = FileSettings.model_validate(selected)
    validate_spool(settings, require_existing=True)
    return settings


def configure(path: Path, default_spool: Path) -> None:
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise ValueError("interactive setup requires a terminal; use --import-env for migration")
    previous = _private_text(path) if path.exists() else None
    old = SavedConfig.model_validate_json(previous).settings if previous else None
    print(f"Vega Collector {COLLECTOR_VERSION}\nConfiguration: {path}")
    if old:
        print(f"Keeping identity {old.id} / {old.node_id} and state {old.spool_path}.")
        node, agent, spool = old.node_id, old.id, old.spool_path
    else:
        print("Existing installations must keep their original identity and spool.")
        node = input("Provisioned node ID: ").strip()
        agent = input(f"Provisioned agent ID [agent-{node}]: ").strip() or f"agent-{node}"
        raw = input("Existing spool path (blank only for a NEW identity): ").strip()
        spool = Path(raw).expanduser().absolute() if raw else default_spool
        if raw and not spool.is_file():
            raise ValueError("existing spool path was not found")
        if not raw and not spool.exists():
            if (
                input("Is this a NEW provisioned collector identity? [y/N]: ").strip().lower()
                != "y"
            ):
                raise ValueError("use --import-env to preserve an existing Collector")
    url = input(f"ARIS HTTPS URL{f' [{old.api_url}]' if old else ''}: ").strip()
    secret = getpass.getpass(
        "Node token (hidden; blank keeps existing token): " if old else "Node token (hidden): "
    )
    settings = FileSettings(
        **{
            **(old.model_dump() if old else {}),
            "id": agent,
            "node_id": node,
            "spool_path": spool,
            "api_url": url or (old.api_url if old else ""),
            "token": secret or (old.token if old else ""),
        }
    )
    save_config(path, settings, previous=previous)
    print(f"Configuration saved to {path} (0600). Run the executable again to start.")


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Vega Collector standalone executable")
    parser.add_argument(
        "--version", action="version", version=f"Vega Collector {COLLECTOR_VERSION}"
    )
    parser.add_argument("--config", type=Path, help="Use an explicit private configuration file")
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--configure", action="store_true", help="Set up or rotate URL/token interactively"
    )
    action.add_argument(
        "--import-env", type=Path, help="Import an existing private .env.agent and retain its spool"
    )
    action.add_argument(
        "--paths", action="store_true", help="Show configuration/state locations without secrets"
    )
    action.add_argument(
        "--inspect",
        action="store_true",
        help="Read-only hardware inspection, without configuration or network",
    )
    action.add_argument(
        "--spool-status", action="store_true", help="Read-only existing spool inspection"
    )
    action.add_argument(
        "--build-info", action="store_true", help="Show version and embedded build provenance"
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--log-level", choices=("debug", "info", "warning", "error"), default="info"
    )
    parser.add_argument("--fixture", type=Path, help="Explicit offline GPU fixture for validation")
    args = parser.parse_args()
    if args.build_info:
        build = Path(__file__).with_name("build_info.json")
        print(
            build.read_text()
            if build.exists()
            else json.dumps({"collector_version": COLLECTOR_VERSION, "packaged": False})
        )
        return
    if args.inspect:
        collector_main(["--inspect"])
        return
    try:
        config, spool = default_paths()
        config = args.config.expanduser().absolute() if args.config else config
        if args.paths:
            saved = load_config(config) if config.exists() else None
            print(
                json.dumps(
                    {
                        "config": str(config),
                        "spool": str(saved.spool_path if saved else spool),
                        "configured": saved is not None,
                    }
                )
            )
            return
        if args.import_env:
            save_config(config, import_environment(args.import_env.expanduser().absolute()))
            print(f"Configuration saved to {config}; existing identity and spool retained.")
            return
        if args.configure:
            configure(config, spool)
            return
        if not config.exists():
            if sys.stdin.isatty() and sys.stderr.isatty():
                configure(config, spool)
                return
            raise ValueError("configuration missing")
        settings = load_config(config)
        validate_spool(settings)
    except (OSError, ValueError) as exc:
        print(
            f"Configuration unavailable ({type(exc).__name__}). "
            "Use --configure, or --import-env PATH for an existing installation.",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    forwarded = ["--log-level", args.log_level]
    if args.once:
        forwarded.append("--once")
    if args.spool_status:
        forwarded.append("--spool-status")
    if args.fixture:
        forwarded.extend(("--fixture", str(args.fixture)))
    collector_main(forwarded, settings=settings)


if __name__ == "__main__":
    main()
