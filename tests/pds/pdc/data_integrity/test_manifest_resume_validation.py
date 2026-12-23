"""Tests for validating an existing manifest before resuming a build (no AWS access)."""
import sqlite3

import pytest
from pds.pdc.data_integrity import build_s3_checksum_manifest as bsm


def write_manifest(path, rows, header=True):
    lines = [",".join(bsm.CSV_HEADERS)] if header else []
    lines += [",".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n")


def row(bucket, key):
    return [bucket, key, "1", "CRC64NVME", "FULL_OBJECT", "c", "e"]


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE processed_keys (key TEXT NOT NULL PRIMARY KEY)")
    return c


def test_a_matching_manifest_passes(tmp_path, conn):
    p = tmp_path / "m.csv"
    write_manifest(p, [row("b", "k1"), row("b", "k2")])
    conn.executemany("INSERT INTO processed_keys VALUES (?)", [("k1",), ("k2",)])
    bsm.validate_manifest_for_resume(conn, str(p), "b", check_db_keys=True)


def test_a_manifest_for_another_bucket_is_rejected(tmp_path, conn):
    p = tmp_path / "m.csv"
    write_manifest(p, [row("other", "k1")])
    with pytest.raises(bsm.ManifestMismatchError):
        bsm.validate_manifest_for_resume(conn, str(p), "b", check_db_keys=False)


def test_a_missing_or_headerless_manifest_is_rejected(tmp_path, conn):
    with pytest.raises(bsm.ManifestMismatchError):
        bsm.validate_manifest_for_resume(conn, str(tmp_path / "none.csv"), "b", check_db_keys=True)
    p = tmp_path / "m.csv"
    write_manifest(p, [row("b", "k1")], header=False)
    with pytest.raises(bsm.ManifestMismatchError):
        bsm.validate_manifest_for_resume(conn, str(p), "b", check_db_keys=True)


def test_a_truncated_manifest_is_rejected(tmp_path, conn):
    p = tmp_path / "m.csv"
    write_manifest(p, [row("b", "k1")])
    conn.executemany("INSERT INTO processed_keys VALUES (?)", [("k1",), ("k2",)])
    with pytest.raises(bsm.ManifestMismatchError):
        bsm.validate_manifest_for_resume(conn, str(p), "b", check_db_keys=True)
