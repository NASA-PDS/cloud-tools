"""Tests for the CloudFront log reorganizer and the copy tool's state binding (no AWS access)."""
import pytest
from botocore.exceptions import ClientError
from pds.pdc.data_integrity import copy_missing_objects as cmo
from pds.pdc.data_integrity import reorganize_cloudfront_logs as rcl


class FakeS3:
    def __init__(self, objects):
        self.objects = objects
        self.deleted = []

    def head_object(self, Bucket, Key, ChecksumMode=None):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return self.objects[Key]

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)
        self.objects.pop(Key, None)


def head(size=10, etag="e1"):
    return {"ContentLength": size, "ETag": f'"{etag}"'}


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3({})
    monkeypatch.setattr(rcl, "_s3_client", lambda session: fake)
    return fake


def test_a_missing_destination_is_reported_as_none(s3):
    s3.objects["src"] = head()
    assert rcl._destination_matches_source(None, "b", "src", "dst") is None


def test_a_destination_that_is_the_same_object_matches(s3):
    s3.objects.update({"src": head(), "dst": head()})
    assert rcl._destination_matches_source(None, "b", "src", "dst") is True


def test_a_different_object_at_the_destination_does_not_match(s3):
    s3.objects.update({"src": head(), "dst": head(size=11)})
    assert rcl._destination_matches_source(None, "b", "src", "dst") is False
    s3.objects["dst"] = head(etag="other")
    assert rcl._destination_matches_source(None, "b", "src", "dst") is False


def test_multipart_objects_match_only_on_a_shared_checksum(s3):
    s3.objects.update({"src": head(etag="a-3"), "dst": head(etag="b-3")})
    assert rcl._destination_matches_source(None, "b", "src", "dst") is False  # sizes agree, nothing proves it
    s3.objects["src"]["ChecksumCRC64NVME"] = s3.objects["dst"]["ChecksumCRC64NVME"] = "c1"
    assert rcl._destination_matches_source(None, "b", "src", "dst") is True
    s3.objects["dst"]["ChecksumCRC64NVME"] = "c2"
    assert rcl._destination_matches_source(None, "b", "src", "dst") is False


def test_an_sse_kms_etag_is_not_treated_as_a_content_hash(s3):
    s3.objects.update({"src": head(), "dst": head()})
    s3.objects["src"]["ServerSideEncryption"] = "aws:kms"
    assert rcl._destination_matches_source(None, "b", "src", "dst") is False
    s3.objects["src"].pop("ServerSideEncryption")
    s3.objects["dst"]["SSECustomerAlgorithm"] = "AES256"
    assert rcl._destination_matches_source(None, "b", "src", "dst") is False


def test_sources_that_map_to_one_destination_are_all_left_in_place():
    candidates = [
        ("a/E1.2026-01-01-00.x.gz", "2026", "01", "01", "E1.2026-01-01-00.x.gz"),
        ("b/E1.2026-01-01-00.x.gz", "2026", "01", "01", "E1.2026-01-01-00.x.gz"),
        ("c/E2.2026-01-01-00.y.gz", "2026", "01", "01", "E2.2026-01-01-00.y.gz"),
    ]
    unique, collisions = rcl._split_colliding(candidates, "logs")
    assert [c[0] for c in unique] == ["c/E2.2026-01-01-00.y.gz"]
    assert collisions == {
        "logs/year=2026/month=01/day=01/E1.2026-01-01-00.x.gz": ["a/E1.2026-01-01-00.x.gz", "b/E1.2026-01-01-00.x.gz"]
    }


def test_a_destination_whose_source_is_already_gone_counts_as_a_finished_move(s3):
    s3.objects["dst"] = head()
    assert rcl._destination_matches_source(None, "b", "src", "dst") is True


def test_deleting_a_copied_source_removes_only_the_source(s3):
    s3.objects.update({"src": head(), "dst": head()})
    rcl._delete_source(None, "b", "src", dry_run=False)
    assert s3.deleted == ["src"] and "dst" in s3.objects
    rcl._delete_source(None, "b", "dst", dry_run=True)
    assert "dst" in s3.objects


def test_the_copy_state_is_bound_to_its_destination():
    conn = cmo.init_db(":memory:")
    config = {"dest_bucket": "a", "dest_region": "r", "dest_prefix": "", "storage_class": "STANDARD"}
    cmo.bind_state_to_destination(conn, config)
    cmo.bind_state_to_destination(conn, config)
    with pytest.raises(cmo.StateConfigMismatchError):
        cmo.bind_state_to_destination(conn, {**config, "dest_bucket": "b"})


def test_a_regenerated_manifest_with_a_changed_size_is_refused(tmp_path):
    conn = cmo.init_db(":memory:")
    manifest = tmp_path / "m.csv"
    manifest.write_text("bucket,key,size\nb,k1,10\n")
    assert cmo.load_manifest(conn, [str(manifest)], None) == 1
    assert cmo.load_manifest(conn, [str(manifest)], None) == 1  # the same manifest again is fine
    manifest.write_text("bucket,key,size\nb,k1,11\n")
    with pytest.raises(cmo.ManifestConflictError):
        cmo.load_manifest(conn, [str(manifest)], None)


def test_only_flat_log_keys_match():
    assert rcl._LOG_RE.match("E1ABC.2026-05-01-03.deadbeef.gz")
    assert rcl._LOG_RE.match("other/app/E1ABC.2026-05-01-03.deadbeef.gz") is None


def test_every_shared_checksum_must_agree(s3):
    s3.objects.update({"src": head(), "dst": head()})
    s3.objects["src"].update(ChecksumCRC64NVME="c1", ChecksumSHA256="s1")
    s3.objects["dst"].update(ChecksumCRC64NVME="c1", ChecksumSHA256="s2")
    assert rcl._destination_matches_source(None, "b", "src", "dst") is False


def test_a_conditional_copy_that_loses_the_race_changes_nothing(s3):
    def copy_object(**kwargs):
        assert kwargs["IfNoneMatch"] == "*"
        raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "CopyObject")

    s3.copy_object = copy_object
    s3.objects["src"] = head()
    assert rcl._move_object(None, "b", "src", "dst", dry_run=False, overwrite=False) is False
    assert s3.deleted == []
