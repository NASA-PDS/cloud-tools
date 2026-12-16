"""Tests for the CloudFront log reorganizer and the copy tool's state binding (no AWS access)."""
import pytest
from botocore.exceptions import ClientError

from pds.pdc.data_integrity import copy_missing_objects as cmo
from pds.pdc.data_integrity import reorganize_cloudfront_logs as rcl


class FakeS3:
    def __init__(self, objects):
        self.objects = objects
        self.deleted = []

    def head_object(self, Bucket, Key):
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
