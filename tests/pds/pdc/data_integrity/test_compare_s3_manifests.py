"""Tests for comparing S3 checksum manifests (no AWS access)."""
import csv

import pytest

from pds.pdc.data_integrity import compare_s3_manifests as cm

HEADER = ["bucket", "key", "size", "checksum_algorithm", "checksum_type", "checksum_value", "etag"]


def write_manifest(path, rows, header=HEADER):
    with open(path, "w", newline="") as fh:
        writer = csv.writer(fh)
        if header:
            writer.writerow(header)
        writer.writerows(rows)
    return str(path)


def row(key, size="10", ctype="CRC64NVME", value="v1", etag="e1", bucket="b", algo="CRC64NVME"):
    return [bucket, key, size, algo, ctype, value, etag]


def run(tmp_path, monkeypatch, old, new):
    argv = [
        "compare",
        "--old",
        old,
        "--new",
        new,
        "--missing-output",
        str(tmp_path / "missing.csv"),
        "--unverifiable-output",
        str(tmp_path / "unverifiable.csv"),
        "--weak-output",
        str(tmp_path / "weak.csv"),
        "--matched-output",
        str(tmp_path / "matched.csv"),
    ]
    monkeypatch.setattr("sys.argv", argv)
    return cm.main()


def test_a_later_manifest_with_reordered_columns_is_keyed_by_its_own_header(tmp_path):
    first = write_manifest(tmp_path / "a.csv", [row("k1")])
    reordered = ["key", "bucket", "size", "checksum_algorithm", "checksum_type", "checksum_value", "etag"]
    second = write_manifest(tmp_path / "b.csv", [["k2", "b", "10", "CRC64NVME", "CRC64NVME", "v2", "e2"]], reordered)
    rows = list(cm._iter_rows([first, second]))
    assert [(r["bucket"], r["key"], r["checksum_value"]) for r in rows] == [("b", "k1", "v1"), ("b", "k2", "v2")]


def test_a_later_manifest_with_an_incompatible_header_is_rejected_not_read_as_data(tmp_path):
    first = write_manifest(tmp_path / "a.csv", [row("k1")])
    second = write_manifest(tmp_path / "b.csv", [row("k2") + ["x"]], HEADER + ["extra"])
    with pytest.raises(cm.ManifestHeaderError):
        list(cm._iter_rows([first, second]))


def test_a_later_manifest_without_a_header_is_read_with_the_first_ones_columns(tmp_path):
    first = write_manifest(tmp_path / "a.csv", [row("k1")])
    second = write_manifest(tmp_path / "b.csv", [row("k2", value="v2")], header=None)
    assert [r["key"] for r in cm._iter_rows([first, second])] == ["k1", "k2"]


def test_a_matching_comparison_passes(tmp_path, monkeypatch):
    old = write_manifest(tmp_path / "old.csv", [row("k1")])
    new = write_manifest(tmp_path / "new.csv", [row("renamed")])
    assert run(tmp_path, monkeypatch, old, new) == 0


def test_a_comparison_with_an_object_that_has_no_usable_checksum_fails(tmp_path, monkeypatch):
    old = write_manifest(tmp_path / "old.csv", [row("k1", ctype="", value="")])
    new = write_manifest(tmp_path / "new.csv", [row("k1")])
    assert run(tmp_path, monkeypatch, old, new) == 1
    with open(tmp_path / "unverifiable.csv", newline="") as fh:
        assert [r["reason"] for r in csv.DictReader(fh)] == ["no_checksum"]


def test_a_missing_object_fails(tmp_path, monkeypatch):
    old = write_manifest(tmp_path / "old.csv", [row("k1", value="gone")])
    new = write_manifest(tmp_path / "new.csv", [row("k1")])
    assert run(tmp_path, monkeypatch, old, new) == 1


def test_a_native_checksum_missing_from_new_is_not_rescued_by_a_filename_and_size_match(tmp_path, monkeypatch):
    old = write_manifest(tmp_path / "old.csv", [row("dir/k1", value="gone", etag="abc-3")])
    new = write_manifest(tmp_path / "new.csv", [row("dir/k1", value="other", etag="def")])
    assert run(tmp_path, monkeypatch, old, new) == 1
    with open(tmp_path / "missing.csv", newline="") as fh:
        assert [r["key"] for r in csv.DictReader(fh)] == ["dir/k1"]


def test_an_s3cmd_md5_with_a_multipart_etag_is_confirmed_by_filename_and_size(tmp_path, monkeypatch):
    old = write_manifest(
        tmp_path / "old.csv", [row("dir/k1", ctype="MD5", value="md5", etag="abc-3", algo="S3CMD-MD5")]
    )
    new = write_manifest(tmp_path / "new.csv", [row("other/k1", value="crc", etag="def")])
    assert run(tmp_path, monkeypatch, old, new) == 0


def test_an_ambiguous_filename_and_size_match_is_not_confirmed(tmp_path, monkeypatch):
    old = write_manifest(
        tmp_path / "old.csv", [row("dir/k1", ctype="MD5", value="md5", etag="abc-3", algo="S3CMD-MD5")]
    )
    new = write_manifest(
        tmp_path / "new.csv", [row("a/k1", value="crc1", etag="d1"), row("b/k1", value="crc2", etag="d2")]
    )
    assert run(tmp_path, monkeypatch, old, new) == 1


def test_equal_checksum_values_of_different_algorithms_do_not_match(tmp_path, monkeypatch):
    old = write_manifest(tmp_path / "old.csv", [row("k1", value="AAAA", algo="CRC32")])
    new = write_manifest(tmp_path / "new.csv", [row("k1", value="AAAA", algo="CRC64NVME")])
    assert run(tmp_path, monkeypatch, old, new) == 1
