"""Tests for the manifest builder's resume durability and the Glacier copy tool's dry run (no AWS access)."""
import sqlite3

from pds.pdc.data_integrity import build_s3_checksum_manifest as bm
from pds.pdc.data_integrity import copy_missing_objects as cmo


def test_processed_keys_are_committed_only_after_the_manifest_rows_are_on_disk(tmp_path):
    db_path = str(tmp_path / "m.csv.db")
    conn, _ = bm.open_or_create_db(db_path)
    manifest = tmp_path / "m.csv"
    with open(manifest, "w", newline="", encoding="utf-8") as f:
        f.write("b,k1,1,,,,e\n")
        bm.mark_key_processed(conn, "k1")
        # Not committed yet: a second connection (a crash and restart) sees no processed key.
        other = sqlite3.connect(db_path)
        assert other.execute("SELECT COUNT(*) FROM processed_keys").fetchone()[0] == 0
        bm.checkpoint(f, conn)
        # The row is readable from disk and the key is now recorded as processed.
        assert manifest.read_text() == "b,k1,1,,,,e\n"
        assert other.execute("SELECT COUNT(*) FROM processed_keys").fetchone()[0] == 1
        other.close()
    conn.close()


def test_a_dry_run_restore_is_ready_immediately_so_the_poll_loop_does_not_wait():
    assert cmo._submit_restore(None, "bucket", "key", "Standard", 1, dry_run=True) == "ready"


def test_the_progress_db_is_bound_to_its_bucket_and_prefix(tmp_path):
    conn, _ = bm.open_or_create_db(str(tmp_path / "m.csv.db"))
    bm.bind_db_to_source(conn, "bucket-a", "p/")
    bm.bind_db_to_source(conn, "bucket-a", "p/")
    for bucket, prefix in (("bucket-b", "p/"), ("bucket-a", "q/")):
        try:
            bm.bind_db_to_source(conn, bucket, prefix)
        except bm.StateSourceMismatchError:
            continue
        raise AssertionError("a different source was accepted")
