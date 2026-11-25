"""Finite, explicitly scoped removal of losslessly reconstructible input copies."""

import argparse
import json
import sys
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from aris.apps.ops.identity import read_private
from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.core.db import build_engine, check_database, session_factory
from aris.modules.lyra.derivation_input_schemas import DerivationInputMaintenanceContext
from aris.modules.lyra.derivation_input_service import DerivationInputMaintenance


class DerivationInputConfig(AccessContract):
    enabled: bool = Field(default=False, strict=True)
    database_url: SecretStr = Field(min_length=1, repr=False)
    node_ids: tuple[str, ...] = Field(min_length=1, max_length=8)
    batch_size: int = Field(default=32, ge=1, le=128, strict=True)
    max_batches: int = Field(default=64, ge=1, le=1024, strict=True)

    @model_validator(mode="after")
    def explicit_persistent_scope(self) -> "DerivationInputConfig":
        try:
            url = make_url(self.database_url.get_secret_value())
        except ArgumentError:
            raise ValueError("Input-copy database URL is invalid") from None
        if (
            url.drivername not in {"postgresql+psycopg", "sqlite+pysqlite"}
            or not url.database
            or url.database == ":memory:"
            or len(set(self.node_ids)) != len(self.node_ids)
            or any(
                not node or len(node) > 128 or any(c.isspace() for c in node)
                for node in self.node_ids
            )
        ):
            raise ValueError(
                "Input-copy maintenance requires explicit nodes and a persistent database"
            )
        return self


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--node")
    mode = parser.add_mutually_exclusive_group(required=True)
    for flag in ("validate", "once", "drain"):
        mode.add_argument("--" + flag, action="store_true")
    args = parser.parse_args(argv)
    engine = None
    batches = inputs = removed = 0
    try:
        config = read_private(args.config, DerivationInputConfig)
        if args.validate or not config.enabled:
            print(
                json.dumps(
                    {"state": "valid" if args.validate else "paused", "database_accessed": False}
                )
            )
            return 0
        if args.node not in config.node_ids:
            raise DomainError("PERMISSION_DENIED", "Node is outside this input-copy operation", 403)
        engine = build_engine(config.database_url.get_secret_value())
        check_database(engine)
        service = DerivationInputMaintenance(session_factory(engine))
        limit = 1 if args.once else config.max_batches
        finished = False
        for _ in range(limit):
            selection = service.prepare(args.node, limit=config.batch_size)
            if selection is None:
                finished = True
                break
            result = service.compact(
                DerivationInputMaintenanceContext(request_id="input-copy-cli"), selection
            )
            batches += 1
            if not result.duplicate:
                inputs += result.inputs_deduplicated
                removed += result.bytes_removed
        print(
            json.dumps(
                {
                    "state": "finished" if finished else "limit_reached",
                    "node_id": args.node,
                    "completed_batches": batches,
                    "inputs_deduplicated": inputs,
                    "bytes_removed": removed,
                }
            )
        )
        return 0
    except (ValueError, OSError, DomainError, SQLAlchemyError) as error:
        print(
            json.dumps(
                {
                    "state": "failed",
                    "error_code": error.code
                    if isinstance(error, DomainError)
                    else "DEPENDENCY_UNAVAILABLE",
                    "completed_batches": batches,
                    "inputs_deduplicated": inputs,
                    "bytes_removed": removed,
                }
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
