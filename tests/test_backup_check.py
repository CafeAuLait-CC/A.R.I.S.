import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from aris.apps.ops import backup_check

AT = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)


def prepare(folder, *, content=b"PGDMPfixture", compressed=None, **overrides):
    archive = folder / "sample.dump.gz"
    receipt = folder / "record.json"
    stored = gzip.compress(content) if compressed is None else compressed
    archive.write_bytes(stored)
    data = {
        "path": "/unreadable/original/file.dump.gz",
        "at": AT.isoformat(),
        "schema": "0103",
        "database": "private",
        "cluster_id": "private",
        "version": "private",
        "sha256": hashlib.sha256(stored).hexdigest(),
        "bytes": len(stored),
        "archive_full_stream_readable": True,
        "external_stdlib_gzip": True,
        "decompressed_bytes": len(content),
        "archive_restore_performed": False,
        **overrides,
    }
    receipt.write_text(json.dumps(data))
    archive.chmod(0o600)
    receipt.chmod(0o600)
    return archive, receipt


def test_relocated_copy_without_original_path_is_verified_but_not_restored(tmp_path, monkeypatch):
    paths = prepare(tmp_path)
    monkeypatch.setattr(backup_check, "CHUNK", 3)
    result = backup_check.verify_backup(
        *paths, as_of=AT + timedelta(hours=4), expected_schema="0105", max_age_hours=4
    )
    assert result.schema_matches_requested is False and result.within_requested_age is True
    assert (
        result.matches_receipt
        and result.gzip_stream_verified
        and result.receipt_age_seconds == 14400
    )
    assert not result.restore_tested_by_this_check and not result.recovery_point_verified
    assert "private" not in result.model_dump_json()
    result = backup_check.verify_backup(
        *paths, as_of=AT + timedelta(hours=4, microseconds=1), max_age_hours=4
    )
    assert result.within_requested_age is False and result.schema_matches_requested is None
    assert set(tmp_path.iterdir()) == set(paths)


@pytest.mark.parametrize(
    "invalid",
    [
        {"content": b"not a backup"},
        {"compressed": gzip.compress(b"PGDMPfixture")[:-3]},
        {"decompressed_bytes": 11},
        {"decompressed_bytes": 13},
        {"decompressed_bytes": 2**40},
        {"bytes": True},
        {"bytes": 2**48},
        {"at": "2026-12-14T20:01:00Z"},
        {"at": "2026-12-14T20:00:00"},
        {"external_stdlib_gzip": 1},
        {"archive_full_stream_readable": False},
        {"sha256": "a" * 64},
        {"schema": "invalid"},
    ],
)
def test_reject_bad_receipts_and_truncated_archives(tmp_path, invalid):
    with pytest.raises((OSError, ValueError, EOFError)):
        backup_check.verify_backup(*prepare(tmp_path, **invalid), as_of=AT)


def test_reject_replaced_files_and_duplicate_fields(tmp_path, monkeypatch):
    archive, receipt = prepare(tmp_path)
    original = receipt.read_text()
    receipt.write_text('{"schema":"0103",' + original[1:])
    with pytest.raises(ValueError, match="Duplicate"):
        backup_check.verify_backup(archive, receipt, as_of=AT)
    receipt.write_text(original)
    original_check = backup_check._check_time

    def swap(deadline):
        original_check(deadline)
        if not (tmp_path / "old").exists():
            archive.rename(tmp_path / "old")
            archive.write_bytes(b"x")

    monkeypatch.setattr(backup_check, "_check_time", swap)
    with pytest.raises(ValueError, match="changed"):
        backup_check.verify_backup(archive, receipt, as_of=AT)


def test_private_regular_files_only_and_timeout(tmp_path, monkeypatch):
    archive, receipt = prepare(tmp_path)
    link = tmp_path / "link.dump.gz"
    link.symlink_to(archive)
    with pytest.raises(OSError):
        backup_check.verify_backup(link, receipt, as_of=AT)
    for path in (receipt, archive):
        path.chmod(0o640)
        with pytest.raises(ValueError, match="private"):
            backup_check.verify_backup(archive, receipt, as_of=AT)
        path.chmod(0o600)
    monkeypatch.setattr(backup_check, "MAX_SECONDS", 0)
    with pytest.raises(TimeoutError):
        backup_check.verify_backup(archive, receipt, as_of=AT)


def test_cli_exit_codes_distinguish_integrity_from_freshness(tmp_path, capsys):
    archive, receipt = prepare(tmp_path)
    args = [str(archive), "--receipt", str(receipt)]
    assert backup_check.main(args) == 0
    assert backup_check.main([*args, "--expected-schema", "0105"]) == 2
    archive.write_bytes(b"not valid")
    assert backup_check.main(args) == 1
    output = capsys.readouterr()
    assert not output.err and all(x not in output.out for x in ("private", str(tmp_path), "PGDMP"))
