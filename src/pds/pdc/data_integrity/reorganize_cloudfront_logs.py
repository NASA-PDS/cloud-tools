#!/usr/bin/env python3
r"""Reorganize CloudFront log files in S3 from flat to date-partitioned layout.

Moves objects matching the CloudFront log naming pattern:

  <distribution-id>.<YYYY>-<MM>-<DD>-<HH>.<unique-id>.gz

from the top-level of a bucket into:

  cloudfront/access/w3c/portal-legacy/year=YYYY/month=MM/day=DD/<filename>

The move is a copy followed by a delete — S3 has no native rename.  The script
is idempotent: an object already at the destination is not re-copied, and if it
is the same object as the source (an earlier run stopped before the delete) the
source is deleted to finish the move.  A different object at the destination is
left alone, and an object already in the destination layout is skipped.

Usage
-----
  pdc-reorganize-cloudfront-logs \\
    --bucket pds-logs-prod \\
    --profile my-aws-profile

Optional
--------
  --dest-prefix PREFIX   Base prefix (default: cloudfront/access/w3c/portal-legacy)
  --region REGION        AWS region (default: us-east-1)
  --source-prefix PREFIX Restrict to keys under this prefix (default: scan top level)
  --workers N            Parallel move threads (default: 16)
  --max-objects N        Stop after N objects (smoke test / dry run)
  --dry-run              Print what would happen without making changes
  --overwrite            Overwrite destination if it already exists (default: skip)
  --log-level LEVEL      DEBUG | INFO | WARNING | ERROR (default: INFO)
"""
from __future__ import annotations

import argparse
import concurrent.futures
import logging
import re
import sys
import threading
from typing import Dict
from typing import Iterator
from typing import List
from typing import Optional
from typing import Tuple

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from pds.pdc.migration.s3_common import etag_is_content_md5

log = logging.getLogger(__name__)

_BOTO_CONFIG = Config(retries={"max_attempts": 10, "mode": "standard"})

# Matches: <dist-id>.<YYYY>-<MM>-<DD>-<HH>.<unique>.gz
# Captures year, month, day from the date portion of the key.
_LOG_RE = re.compile(r"^(?P<filename>[^/]+\.(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})-\d{2}\.[0-9a-f]+\.gz)$")

_thread_local = threading.local()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    p = argparse.ArgumentParser(
        description="Reorganize CloudFront log files from flat layout to date-partitioned prefixes.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--bucket", required=True, help="S3 bucket containing the log files")
    p.add_argument("--profile", default=None, help="AWS profile name")
    p.add_argument("--region", default="us-west-2", help="AWS region (default: us-west-2")
    p.add_argument(
        "--dest-prefix",
        default="cloudfront/access/w3c/portal-legacy",
        help="Base destination prefix (default: cloudfront/access/w3c/portal-legacy)",
    )
    p.add_argument(
        "--source-prefix",
        default="",
        help="Restrict listing to keys under this prefix (default: scan entire bucket)",
    )
    p.add_argument("--workers", type=int, default=16, help="Parallel move threads (default: 16)")
    p.add_argument("--max-objects", type=int, default=None, help="Stop after N objects (smoke test)")
    p.add_argument("--dry-run", action="store_true", help="Print actions without making any changes")
    p.add_argument(
        "--overwrite", action="store_true", help="Overwrite destination if it already exists (default: skip)"
    )
    p.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO)",
    )
    return p.parse_args()


# ---------------------------------------------------------------------------
# S3 helpers
# ---------------------------------------------------------------------------


def _s3_client(session: boto3.Session):
    """Return a thread-local S3 client."""
    if not hasattr(_thread_local, "s3"):
        _thread_local.s3 = session.client("s3", config=_BOTO_CONFIG)
    return _thread_local.s3


def _list_objects(session: boto3.Session, bucket: str, prefix: str) -> Iterator[dict]:
    """Yield all object metadata dicts under *prefix* via paginated ListObjectsV2."""
    s3 = session.client("s3", config=_BOTO_CONFIG)
    paginator = s3.get_paginator("list_objects_v2")
    kwargs = {"Bucket": bucket}
    if prefix:
        kwargs["Prefix"] = prefix
    for page in paginator.paginate(**kwargs):
        yield from page.get("Contents", [])


def _dest_key(dest_prefix: str, year: str, month: str, day: str, filename: str) -> str:
    """Build the destination key from parsed date components."""
    return f"{dest_prefix.rstrip('/')}/year={year}/month={month}/day={day}/{filename}"


_CHECKSUM_FIELDS = ("ChecksumCRC64NVME", "ChecksumSHA256", "ChecksumSHA1", "ChecksumCRC32C", "ChecksumCRC32")


def _split_colliding(
    candidates: List[Tuple[str, str, str, str, str]], dest_prefix: str
) -> Tuple[List[Tuple[str, str, str, str, str]], Dict[str, List[str]]]:
    """Separate candidates that map to a destination key of their own from those that share one.

    The destination keeps only the file name, so two sources with the same name and date in different directories
    map to one key.  Moving them would overwrite one copy and delete both sources, so none of them is moved.

    Returns ``(unique_candidates, {destination_key: [source_keys]})`` for the colliding ones.
    """
    by_dst: Dict[str, List[str]] = {}
    for src_key, year, month, day, filename in candidates:
        by_dst.setdefault(_dest_key(dest_prefix, year, month, day, filename), []).append(src_key)
    collisions = {dst: srcs for dst, srcs in by_dst.items() if len(srcs) > 1}
    unique = [c for c in candidates if _dest_key(dest_prefix, c[1], c[2], c[3], c[4]) not in collisions]
    return unique, collisions


def _destination_matches_source(session: boto3.Session, bucket: str, src_key: str, dst_key: str) -> Optional[bool]:
    """Compare an existing destination with its source.

    Returns None if nothing exists at *dst_key*, True if it is provably the same object as the source, and False
    otherwise.  A source that no longer exists counts as a match when the destination exists: the move already
    finished.  Sameness needs equal sizes and an agreeing content hash: a stored checksum that both objects have,
    or else equal single-part ETags.  Every shared checksum must agree.
    Multipart ETags are not content hashes, so two multipart objects without a
    shared checksum are treated as different and left for review.
    """
    s3 = _s3_client(session)
    try:
        dst = s3.head_object(Bucket=bucket, Key=dst_key, ChecksumMode="ENABLED")
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return None
        raise
    try:
        src = s3.head_object(Bucket=bucket, Key=src_key, ChecksumMode="ENABLED")
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return True
        raise
    if src["ContentLength"] != dst["ContentLength"]:
        return False
    shared = [f for f in _CHECKSUM_FIELDS if src.get(f) and dst.get(f)]
    if any(src[f] != dst[f] for f in shared):
        return False
    if shared:
        return True
    if not (etag_is_content_md5(src) and etag_is_content_md5(dst)):
        return False
    return src["ETag"].strip('"') == dst["ETag"].strip('"')


def _delete_source(session: boto3.Session, bucket: str, src_key: str, dry_run: bool) -> None:
    """Delete a source whose copy already exists at the destination."""
    if dry_run:
        log.info("[DRY RUN] delete s3://%s/%s (already copied)", bucket, src_key)
        return
    _s3_client(session).delete_object(Bucket=bucket, Key=src_key)
    log.debug("Deleted s3://%s/%s", bucket, src_key)


def _move_object(
    session: boto3.Session,
    bucket: str,
    src_key: str,
    dst_key: str,
    dry_run: bool,
    overwrite: bool = True,
) -> bool:
    """Copy *src_key* to *dst_key* then delete the source.

    Without *overwrite* the copy is conditional (``If-None-Match: *``), so an object created at the destination
    after the caller's check is never replaced.

    The copy only succeeds if the source still has the ETag seen at the start, and the source is deleted only if
    it still has that ETag after the copy.

    Returns True if the object was moved, False if the destination appeared first or the source changed (the
    source is then not deleted).
    """
    if dry_run:
        log.info("[DRY RUN] s3://%s/%s  ->  s3://%s/%s", bucket, src_key, bucket, dst_key)
        return True

    s3 = _s3_client(session)

    # Pin the source version: the copy only succeeds if the source still has this ETag.
    src_etag = s3.head_object(Bucket=bucket, Key=src_key)["ETag"]

    # Copy
    extra = {} if overwrite else {"IfNoneMatch": "*"}
    try:
        s3.copy_object(
            Bucket=bucket,
            Key=dst_key,
            CopySource={"Bucket": bucket, "Key": src_key},
            CopySourceIfMatch=src_etag,
            MetadataDirective="COPY",
            TaggingDirective="COPY",
            **extra,
        )
    except ClientError as e:
        if not overwrite and e.response["Error"]["Code"] in ("PreconditionFailed", "412"):
            return False
        raise
    log.debug("Copied  s3://%s/%s  ->  s3://%s/%s", bucket, src_key, bucket, dst_key)

    # Delete the source only if it is still the object that was copied; a newer object written there
    # meanwhile is left in place for the next run.
    if s3.head_object(Bucket=bucket, Key=src_key)["ETag"] != src_etag:
        log.warning("s3://%s/%s changed after it was copied; source not deleted", bucket, src_key)
        return False
    s3.delete_object(Bucket=bucket, Key=src_key)
    log.debug("Deleted s3://%s/%s", bucket, src_key)
    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stderr,
    )
    if level != "DEBUG":
        for name in ("boto3", "botocore", "urllib3", "s3transfer"):
            logging.getLogger(name).setLevel(logging.WARNING)


def main() -> int:
    """Reorganize CloudFront log files from flat layout to date-partitioned prefixes."""
    args = parse_args()
    _configure_logging(args.log_level)

    session = boto3.Session(
        profile_name=args.profile,
        region_name=args.region,
    )

    log.info("Bucket:       s3://%s", args.bucket)
    log.info("Source prefix: '%s'  (empty = entire bucket)", args.source_prefix)
    log.info("Dest prefix:  %s", args.dest_prefix)
    log.info("Workers:      %d", args.workers)
    if args.dry_run:
        log.info("DRY RUN — no changes will be made.")
    if args.overwrite:
        log.info("OVERWRITE — existing destination objects will be replaced.")

    # Collect candidate objects
    candidates: List[Tuple[str, str, str, str, str]] = []  # (src_key, year, month, day, filename)
    skipped_no_match = 0

    log.info("Listing objects...")
    for obj in _list_objects(session, args.bucket, args.source_prefix):
        key = obj["Key"]
        # Only files directly under the source prefix are flat CloudFront logs; deeper keys belong to
        # something else and are never moved.
        m = _LOG_RE.match(key[len(args.source_prefix) :] if key.startswith(args.source_prefix) else key)
        if not m:
            skipped_no_match += 1
            log.debug("Skipping (no match): %s", key)
            continue

        candidates.append((key, m.group("year"), m.group("month"), m.group("day"), m.group("filename")))
        if args.max_objects and len(candidates) >= args.max_objects:
            log.info("--max-objects %d reached, stopping list.", args.max_objects)
            break

    log.info("Found %d matching objects (%d skipped — no pattern match).", len(candidates), skipped_no_match)

    candidates, collisions = _split_colliding(candidates, args.dest_prefix)
    for dst, sources in sorted(collisions.items())[:10]:
        log.error("Not moving %d objects that map to the same destination %s: %s", len(sources), dst, sources)
    if collisions:
        log.error("%d destination keys have more than one source; those objects were left in place.", len(collisions))

    if not candidates:
        log.info("Nothing to do.")
        return 1 if collisions else 0

    # Move in parallel
    moved = 0
    skipped_exists = 0
    skipped_in_place = 0
    errors = 0
    lock = threading.Lock()

    def _process(item: Tuple[str, str, str, str, str]) -> None:
        nonlocal moved, skipped_exists, skipped_in_place, errors
        src_key, year, month, day, filename = item
        dst_key = _dest_key(args.dest_prefix, year, month, day, filename)

        try:
            if src_key == dst_key:
                # Already organized (the listing includes the destination prefix): copying onto itself and
                # then deleting the source would delete the object.
                log.debug("Already in place, skipping: %s", src_key)
                with lock:
                    skipped_in_place += 1
                return

            if not args.dry_run and not args.overwrite:
                match = _destination_matches_source(session, args.bucket, src_key, dst_key)
                if match is False:
                    log.debug("A different object already exists at the destination, skipping: %s", dst_key)
                    with lock:
                        skipped_exists += 1
                    return
                if match is True:
                    # An earlier run copied the object but stopped before deleting the source: finish the move.
                    _delete_source(session, args.bucket, src_key, args.dry_run)
                    with lock:
                        moved += 1
                    return

            if not _move_object(session, args.bucket, src_key, dst_key, args.dry_run, args.overwrite):
                # Another writer created the destination after the check above: decide again, delete nothing blindly.
                if _destination_matches_source(session, args.bucket, src_key, dst_key):
                    _delete_source(session, args.bucket, src_key, args.dry_run)
                    with lock:
                        moved += 1
                else:
                    with lock:
                        skipped_exists += 1
                return

            with lock:
                moved += 1
                if moved in {1, 10, 100} or moved % 500 == 0:
                    log.info("Progress: %d moved, %d skipped (dest exists), %d errors", moved, skipped_exists, errors)

        except ClientError as e:
            log.error("Failed to move s3://%s/%s: %s", args.bucket, src_key, e)
            with lock:
                errors += 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(_process, candidates))

    log.info("=== Summary ===")
    log.info("Moved:   %d", moved)
    log.info("Skipped (a different object is at the destination): %d", skipped_exists)
    log.info("Skipped (already in the destination layout): %d", skipped_in_place)
    log.info("Errors:  %d", errors)

    return 1 if errors or collisions else 0


if __name__ == "__main__":
    raise SystemExit(main())
