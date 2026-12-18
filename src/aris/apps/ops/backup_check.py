"""Offline verification of a private custom-format backup against a trusted receipt."""

import argparse
import gzip
import hashlib
import json
import os
import re
import stat
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any, BinaryIO, Literal

from pydantic import AwareDatetime, Field, StrictBool

from aris.core.contracts import Contract

MAX_RECEIPT = 65536
MAX_ARCHIVE = 16 * 1024**3
MAX_EXPANDED = 64 * 1024**3
CHUNK = 1024**2
MAX_SECONDS = 180


class BackupCheck(Contract):
    verified_at: AwareDatetime
    receipt_at: AwareDatetime
    receipt_age_seconds: int = Field(ge=0)
    source_schema: str
    compressed_bytes: int
    decompressed_bytes: int
    matches_receipt: Literal[True] = True
    gzip_stream_verified: Literal[True] = True
    schema_matches_requested: StrictBool | None
    within_requested_age: StrictBool | None
    restore_tested_by_this_check: Literal[False] = False
    recovery_point_verified: Literal[False] = False


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _read_private(path: Path, limit: int) -> Iterator[BinaryIO]:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        initial = os.fstat(fd)
        if (
            not stat.S_ISREG(initial.st_mode)
            or initial.st_mode & 0o077
            or initial.st_uid != os.geteuid()
            or not 0 < initial.st_size <= limit
        ):
            raise ValueError("Expected a bounded private file")
        yield stream
        if not _identity(initial) == _identity(os.fstat(fd)) == _identity(path.lstat()):
            raise ValueError("Input changed during verification")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate receipt field")
    return fields


def _check_time(deadline: float) -> None:
    if monotonic() >= deadline:
        raise TimeoutError("Verification deadline reached")


def verify_backup(
    archive: Path,
    receipt: Path,
    *,
    as_of: datetime,
    expected_schema: str | None = None,
    max_age_hours: int | None = None,
) -> BackupCheck:
    """Inspect explicitly supplied inputs only. Never execute restore or trust a stored path."""
    if (
        not archive.name.endswith(".dump.gz")
        or receipt.suffix != ".json"
        or as_of.tzinfo is None
        or (expected_schema is not None and not re.fullmatch("[0-9]{4}", expected_schema))
        or (
            max_age_hours is not None
            and (type(max_age_hours) is not int or not 1 <= max_age_hours <= 87600)
        )
    ):
        raise ValueError("Invalid verification inputs")
    deadline = monotonic() + MAX_SECONDS
    with _read_private(receipt, MAX_RECEIPT) as record:
        data = json.loads(record.read(MAX_RECEIPT + 1).decode("utf-8"), object_pairs_hook=_unique)
        if (
            not isinstance(data, dict)
            or data.get("external_stdlib_gzip") is not True
            or data.get("archive_full_stream_readable") is not True
            or not isinstance(data.get("schema"), str)
            or not re.fullmatch("[0-9]{4}", data["schema"])
            or not isinstance(data.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", data["sha256"])
            or type(data.get("bytes")) is not int
            or not 0 < data["bytes"] <= MAX_ARCHIVE
            or type(data.get("decompressed_bytes")) is not int
            or not 5 < data["decompressed_bytes"] <= MAX_EXPANDED
            or not isinstance(data.get("at"), str)
        ):
            raise ValueError("Unsupported receipt")
        at = datetime.fromisoformat(data["at"])
        if at.tzinfo is None or at.astimezone(UTC) > as_of.astimezone(UTC):
            raise ValueError("Invalid receipt time")
        age = as_of.astimezone(UTC) - at.astimezone(UTC)
        with _read_private(archive, MAX_ARCHIVE) as raw:
            if os.fstat(raw.fileno()).st_size != data["bytes"]:
                raise ValueError("Size differs from receipt")
            digest = hashlib.sha256()
            remaining = data["bytes"]
            while remaining:
                _check_time(deadline)
                part = raw.read(min(CHUNK, remaining))
                if not part:
                    raise ValueError("Incomplete archive")
                digest.update(part)
                remaining -= len(part)
            if digest.hexdigest() != data["sha256"]:
                raise ValueError("Checksum differs from receipt")
            raw.seek(0)
            # The extra byte forces a gzip trailer/CRC check even at the size limit.
            with gzip.GzipFile(fileobj=raw, mode="rb") as unpacked:
                if unpacked.read(5) != b"PGDMP":
                    raise ValueError("Missing custom archive signature")
                total = 5
                while total <= data["decompressed_bytes"]:
                    _check_time(deadline)
                    part = unpacked.read(min(CHUNK, data["decompressed_bytes"] - total + 1))
                    if not part:
                        break
                    total += len(part)
                if total != data["decompressed_bytes"]:
                    raise ValueError("Expanded length differs from receipt")
    _check_time(deadline)
    return BackupCheck(
        verified_at=as_of,
        receipt_at=at,
        receipt_age_seconds=int(age.total_seconds()),
        source_schema=data["schema"],
        compressed_bytes=data["bytes"],
        decompressed_bytes=total,
        schema_matches_requested=data["schema"] == expected_schema if expected_schema else None,
        within_requested_age=age <= timedelta(hours=max_age_hours) if max_age_hours else None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--expected-schema", help="Compare the recorded revision to this revision")
    parser.add_argument("--max-age-hours", type=int, help="Optional receipt age limit, not an RPO")
    args = parser.parse_args(argv)
    try:
        result = verify_backup(
            args.archive,
            args.receipt,
            as_of=datetime.now(UTC),
            expected_schema=args.expected_schema,
            max_age_hours=args.max_age_hours,
        )
    except (ValueError, OSError, OverflowError, EOFError, RecursionError, zlib.error):
        print(json.dumps({"verified": False, "restore_tested_by_this_check": False}))
        return 1
    print(result.model_dump_json())
    return 2 if False in (result.schema_matches_requested, result.within_requested_age) else 0


if __name__ == "__main__":
    raise SystemExit(main())
