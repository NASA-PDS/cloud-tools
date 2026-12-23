#!/usr/bin/env python3
r"""Delete the source objects of a migration plan once their content is safely kept elsewhere.

Run this after ``pdc-execute-prefix-migration`` has copied and verified a plan.  It deletes exactly the keys
the plan names and never a whole prefix, so an object added after planning cannot be touched.  The bucket is
versioned, so a delete only adds a delete marker; the data stays recoverable as a noncurrent version until
your lifecycle rule purges it.  Every key is also written to a deletions file before it is deleted, together
with where its content is kept, so a restore stays possible after that window.

What is deleted:

  * The source of every MOVE, RENAME, SUPERSEDE and GARBAGE row, once its copy is verified and the destination
    listing still shows it with the size and ETag that were verified.
  * The source of a DROP row, only if the object that keeps its content has a verified copy and a fresh
    comparison of size, ETag and CRC64NVME between the two agrees.
  * JUNK files (``.DS_Store``, ``._*``, ``.*.swp``), which are not copied.

Just before a source is deleted it is HEAD-ed, and it is deleted only if its size and ETag are still the ones in
the plan.  A key that was overwritten after planning is never deleted, because its new content was not copied.
A delete names the key, not a version, so nothing may write to the source keys while this step runs; an
overwrite between the HEAD and the delete would be hidden behind a delete marker (and stay recoverable as a
noncurrent version).

It refuses to start unless every copy in the plan is verified (use ``--allow-partial`` to delete only the
verified ones), and it refuses a plan that differs from the one the state file was started with or a bucket
other than the one the state file was started for.

You must choose a mode:

  --dry-run   Report what would be deleted and what is blocked.  Deletes nothing.
  --execute   Delete.

Usage
-----
  pdc-delete-migrated-sources \
    --bucket my-bucket \
    --profile my-aws-profile \
    --plan plan_LADEE.csv \
    --dry-run

Optional
--------
  --state FILE         State file written by pdc-execute-prefix-migration (default: <plan>.exec.db)
  --deletions FILE     Record of deleted keys (default: <plan>.deleted.csv)
  --workers N          Parallel request threads (default: 16)
  --allow-partial      Delete the verified copies' sources even though other copies are not verified yet
  --max-objects N      Stop after deleting N source objects in total (run a small slice first, then rerun)
  --region REGION      AWS region (default: us-west-2)
  --log-level LEVEL    DEBUG | INFO | WARNING | ERROR (default: INFO)
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import logging
import sys
import time
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Sequence
from typing import TextIO
from typing import Tuple

import boto3
from botocore.exceptions import ClientError
from pds.pdc.migration.errors import MigrationPlanError
from pds.pdc.migration.errors import MigrationStateError
from pds.pdc.migration.execute_prefix_migration import bind_state_to_bucket
from pds.pdc.migration.execute_prefix_migration import ExecDb
from pds.pdc.migration.execute_prefix_migration import file_sha256
from pds.pdc.migration.execute_prefix_migration import PENDING
from pds.pdc.migration.execute_prefix_migration import SOURCE_CHANGED
from pds.pdc.migration.execute_prefix_migration import SOURCE_DELETED
from pds.pdc.migration.execute_prefix_migration import VERIFIED
from pds.pdc.migration.s3_common import etag_is_content_md5
from pds.pdc.migration.s3_common import list_object_pages
from pds.pdc.migration.s3_common import resumable
from pds.pdc.migration.s3_common import s3_client

log = logging.getLogger(__name__)

# DeleteObjects accepts at most 1000 keys per request.
DELETE_BATCH = 1000

# Reasons a duplicate cannot be deleted yet but may be later, once its kept copy is verified.
_TRANSIENT_SKIPS = ("kept_copy_not_verified", "kept_copy_not_at_destination")

REMOVED = "removed"

# DeleteObjects can report a transient error for single keys inside a successful response; retry those keys.
RETRYABLE_KEY_ERRORS = ("InternalError", "SlowDown", "ServiceUnavailable", "RequestTimeout")
KEY_ERROR_RETRIES = 5
KEY_ERROR_DELAY_SECONDS = 2


def content_matches(a: dict, b: dict) -> Optional[str]:
    """Compare two HeadObject responses for identical content; return the first problem, or None if they match.

    Size must match, and the ETags (only where both are content MD5s: single-part and not SSE-KMS or SSE-C)
    and the CRC64NVME checksums that both objects have must match, with at least one of those two comparable.
    Metadata and content type are deliberately ignored: two objects with the same bytes can differ there.
    """
    if a["ContentLength"] != b["ContentLength"]:
        return "size_mismatch"
    compared = False
    if etag_is_content_md5(a) and etag_is_content_md5(b):
        if a["ETag"].strip('"') != b["ETag"].strip('"'):
            return "etag_mismatch"
        compared = True
    if a.get("ChecksumCRC64NVME") and b.get("ChecksumCRC64NVME"):
        if a["ChecksumCRC64NVME"] != b["ChecksumCRC64NVME"]:
            return "crc64nvme_mismatch"
        compared = True
    return None if compared else "no_comparable_hash"


def source_problem(s3, bucket: str, key: str, size: int, etag: str) -> Optional[str]:
    """Check that *key* is still the object the plan describes; return the problem, or None if it is.

    Returns ``source_missing`` if the key no longer exists, ``source_changed_since_plan`` if its size or ETag
    differ from the plan.
    """
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return "source_missing"
        raise
    if head["ContentLength"] != size or head.get("ETag", "").strip('"') != etag:
        return "source_changed_since_plan"
    return None


def list_destinations(session: boto3.Session, bucket: str, roots: List[str], db: ExecDb) -> int:
    """Record every object under the destination roots (key, size, ETag) so copies can be checked in bulk."""
    s3 = s3_client(session)
    db.clear_listing()
    total = 0
    for root in roots:
        for page in list_object_pages(s3, bucket, root):
            items = [(o["Key"], o["Size"], o["ETag"].strip('"')) for o in page.get("Contents", [])]
            db.store_listing(items)
            total += len(items)
            if total and total % 500000 < len(items):
                log.info("    listed %d destination objects so far", total)
    return total


def delete_keys(s3, bucket: str, keys: List[str]) -> List[str]:
    """Delete *keys* in one request and return the keys that failed.

    On a versioned bucket this adds delete markers; it never removes a stored version.
    """
    pending = list(keys)
    for attempt in range(KEY_ERROR_RETRIES + 1):
        response = s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in pending], "Quiet": True})
        errors = response.get("Errors", [])
        if not errors:
            return []
        for e in errors[:5]:
            log.warning("S3 refused to delete %s: %s (%s)", e.get("Key"), e.get("Code"), e.get("Message"))
        if attempt == KEY_ERROR_RETRIES or any(e.get("Code") not in RETRYABLE_KEY_ERRORS for e in errors):
            return [e["Key"] for e in errors]
        pending = [e["Key"] for e in errors]
        time.sleep(KEY_ERROR_DELAY_SECONDS * 2**attempt)
    return pending


def delete_resumably(session: boto3.Session, bucket: str, keys: List[str]) -> List[str]:
    """Delete *keys*, turning a network or credential failure into a clean, resumable stop.  Returns refused keys."""
    return resumable(lambda: delete_keys(s3_client(session), bucket, keys))


def _record(writer: Any, fh: TextIO, rows: List[Tuple[str, str, str, int, str]]) -> None:
    """Write the deletion record for *rows* and flush it to disk before anything is deleted."""
    writer.writerows(rows)
    fh.flush()


def _unchanged_sources(
    session: boto3.Session,
    bucket: str,
    pool: concurrent.futures.Executor,
    rows: Sequence[tuple],
    db: ExecDb,
    copies: bool,
) -> List[tuple]:
    """Return the rows whose source is still the object the plan describes; set the others aside.

    Each source is HEAD-ed just before it is deleted.  A source that no longer exists is recorded as gone, and one
    whose size or ETag differs from the plan (it was overwritten after planning, so its new content was never
    copied) is flagged and never deleted.  *rows* are ``(src_key, ..., size, etag)`` with size and etag last.
    """

    def check(row: tuple) -> Optional[str]:
        return resumable(lambda: source_problem(s3_client(session), bucket, row[0], row[-2], row[-1]))

    problems = list(pool.map(check, rows))
    keep = [r for r, p in zip(rows, problems) if p is None]
    gone = [r[0] for r, p in zip(rows, problems) if p == "source_missing"]
    changed = [(r[0], p) for r, p in zip(rows, problems) if p not in (None, "source_missing")]
    if copies:
        db.mark_sources_deleted(gone)
        db.set_states([(SOURCE_CHANGED, note, key) for key, note in changed])
    else:
        db.set_removal_states([(REMOVED, None, key) for key in gone])
        db.set_removal_states([("skipped", note, key) for key, note in changed])
    if changed:
        log.warning(
            "%d sources changed since the plan and were NOT deleted, for example %s", len(changed), changed[0][0]
        )
    return keep


def delete_copied_sources(
    session: boto3.Session,
    bucket: str,
    db: ExecDb,
    writer: Any,
    fh: TextIO,
    workers: int,
    limit: Optional[int] = None,
) -> int:
    """Delete the sources of verified copies that are still present at their destination.  Returns the count.

    Stops after *limit* deletions when a limit is given.
    """
    after = ""
    deleted = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            want = DELETE_BATCH * workers if limit is None else min(DELETE_BATCH * workers, limit - deleted)
            if want <= 0:
                return deleted
            candidates = db.next_deletable_copies(after, want)
            if not candidates:
                return deleted
            after = candidates[-1][0]
            rows = _unchanged_sources(session, bucket, pool, candidates, db, copies=True)
            if not rows:
                continue
            chunks = [rows[i : i + DELETE_BATCH] for i in range(0, len(rows), DELETE_BATCH)]
            _record(writer, fh, [(src, "COPIED", dst, size, etag) for src, dst, size, etag in rows])
            outcomes = pool.map(lambda chunk: delete_resumably(session, bucket, [c[0] for c in chunk]), chunks)
            for chunk, failed in zip(chunks, outcomes):
                refused = set(failed)
                ok = [c[0] for c in chunk if c[0] not in refused]
                db.mark_sources_deleted(ok)
                deleted += len(ok)
                if failed:
                    raise MigrationStateError(f"{len(failed)} deletes were refused, for example {failed[0]}")
            log.info("    deleted %d sources of copied objects so far", deleted)


def delete_duplicates(
    session: boto3.Session,
    bucket: str,
    db: ExecDb,
    writer: Any,
    fh: TextIO,
    workers: int,
    limit: Optional[int] = None,
) -> Tuple[int, int]:
    """Delete DROP sources whose content is kept by a verified copy.  Returns ``(deleted, skipped)``.

    Stops after *limit* deletions when a limit is given.
    """
    after = ""
    deleted = skipped = 0

    def check(row: Tuple[str, str, int, str]):
        src, reference, size, etag = row
        kept = db.kept_copy(reference)
        if kept is None or kept[3] not in (VERIFIED, SOURCE_DELETED):
            return row, None, "kept_copy_not_verified"
        dst, kept_size, kept_etag, _ = kept
        if not db.seen_at_destination(dst, kept_size, kept_etag):
            return row, None, "kept_copy_not_at_destination"
        s3 = s3_client(session)
        try:
            mine = s3.head_object(Bucket=bucket, Key=src, ChecksumMode="ENABLED")
            theirs = s3.head_object(Bucket=bucket, Key=dst, ChecksumMode="ENABLED")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return row, None, "missing"
            raise
        if mine["ContentLength"] != size or mine.get("ETag", "").strip('"') != etag:
            return row, None, "source_changed_since_plan"
        problem = content_matches(mine, theirs)
        return row, (dst if problem is None else None), problem or ""

    def checked(row: Tuple[str, str, int, str]):
        return resumable(lambda: check(row))

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            want = DELETE_BATCH if limit is None else min(DELETE_BATCH, limit - deleted)
            if want <= 0:
                return deleted, skipped
            rows = db.next_removals("DROP", after, want)
            if not rows:
                return deleted, skipped
            after = rows[-1][0]
            results = list(pool.map(checked, rows))
            good = [(r, dst) for r, dst, _ in results if dst]
            # A kept copy that is not verified yet may be verified later, so such a row stays pending (with the
            # reason as its note) and a later run reconsiders it; any other reason is final.
            db.set_removal_states(
                [
                    (PENDING if note in _TRANSIENT_SKIPS else "skipped", note, r[0])
                    for r, dst, note in results
                    if not dst
                ]
            )
            skipped += len(rows) - len(good)
            if not good:
                continue
            _record(writer, fh, [(r[0], "DROP", dst, r[2], r[3]) for r, dst in good])
            failed = set(delete_resumably(session, bucket, [r[0] for r, _ in good]))
            db.set_removal_states([(REMOVED, None, r[0]) for r, _ in good if r[0] not in failed])
            deleted += len(good) - len(failed)
            if failed:
                raise MigrationStateError(f"{len(failed)} deletes were refused, for example {sorted(failed)[0]}")
            log.info("    deleted %d duplicate sources so far (%d skipped)", deleted, skipped)


def delete_junk(
    session: boto3.Session,
    bucket: str,
    db: ExecDb,
    writer: Any,
    fh: TextIO,
    limit: Optional[int] = None,
    workers: int = 16,
) -> int:
    """Delete the JUNK files named in the plan, if still as planned.  Returns the count.

    A junk key whose size or ETag no longer matches the plan (something else was written there) is skipped.
    Stops after *limit* deletions if given.
    """
    deleted = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            want = DELETE_BATCH if limit is None else min(DELETE_BATCH, limit - deleted)
            if want <= 0:
                return deleted
            candidates = db.next_removals("JUNK", "", want)
            if not candidates:
                return deleted
            rows = _unchanged_sources(session, bucket, pool, candidates, db, copies=False)
            if not rows:
                continue
            _record(writer, fh, [(src, "JUNK", "", size, etag) for src, _, size, etag in rows])
            failed = set(delete_resumably(session, bucket, [r[0] for r in rows]))
            db.set_removal_states([(REMOVED, None, r[0]) for r in rows if r[0] not in failed])
            deleted += len(rows) - len(failed)
            if failed:
                raise MigrationStateError(f"{len(failed)} deletes were refused, for example {sorted(failed)[0]}")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    p = argparse.ArgumentParser(
        description="Delete migrated source objects once their content is safely kept elsewhere.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--bucket", required=True, help="S3 bucket the plan was made for")
    p.add_argument("--profile", default=None, help="AWS profile name")
    p.add_argument("--region", default="us-west-2", help="AWS region (default: us-west-2)")
    p.add_argument("--plan", required=True, help="Plan CSV written by pdc-plan-prefix-migration")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Report what would be deleted; delete nothing")
    mode.add_argument("--execute", action="store_true", help="Delete")
    p.add_argument("--state", default=None, help="State file (default: <plan>.exec.db)")
    p.add_argument("--deletions", default=None, help="Record of deleted keys (default: <plan>.deleted.csv)")
    p.add_argument("--workers", type=int, default=16, help="Parallel request threads (default: 16)")
    p.add_argument("--allow-partial", action="store_true", help="Delete verified copies even if others are not")
    p.add_argument(
        "--max-objects",
        type=int,
        default=None,
        help="Stop after deleting this many source objects in total; run a small slice first, then rerun without it",
    )
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return p.parse_args(argv)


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


def summarize_plan(db: ExecDb) -> Dict[str, int]:
    """Log how many removals are eligible and why the others are not.  Returns the headline counts."""
    counts = db.counts()
    unverified = sum(n for state, (n, _) in counts.items() if state not in (VERIFIED, SOURCE_DELETED))
    copies = db.copy_counts_by_deletability()
    removals = db.removal_counts()
    log.info(
        "Copies: %d verified and present at the destination, %d verified but not seen there",
        copies["deletable"],
        copies["blocked"],
    )
    log.info("Copies not verified yet: %d", unverified)
    log.info(
        "Duplicates (DROP) pending: %d   Junk pending: %d",
        removals.get(("DROP", "pending"), 0),
        removals.get(("JUNK", "pending"), 0),
    )
    return {"unverified": unverified, "blocked": copies["blocked"], **copies}


def main() -> int:
    """Delete the sources of a verified migration plan."""
    args = parse_args()
    _configure_logging(args.log_level)
    state_path = args.state or f"{args.plan}.exec.db"
    session = boto3.Session(profile_name=args.profile, region_name=args.region)

    db = ExecDb(state_path)
    try:
        stored = db.meta("plan_sha256")
        if stored is None:
            raise MigrationStateError(f"{state_path} has no plan loaded; run pdc-execute-prefix-migration first.")
        if stored != file_sha256(args.plan):
            raise MigrationStateError("The plan file differs from the one this state file was started with.")
        bind_state_to_bucket(db, args.bucket)
        if db.meta("removals_loaded") is None:
            log.info("Loading the DROP and JUNK rows of the plan")
            db.load_removals(args.plan)
            db.set_meta("removals_loaded", "1")

        roots = sorted(json.loads(db.meta("destination_roots") or "[]"))
        log.info("Listing %d destination prefix(es)", len(roots))
        log.info("Destination objects seen: %d", list_destinations(session, args.bucket, roots, db))
        headline = summarize_plan(db)

        if headline["unverified"] and not args.allow_partial:
            raise MigrationStateError(
                f"{headline['unverified']} copies are not verified yet, or their source changed since the plan. "
                f"Finish pdc-execute-prefix-migration, or use --allow-partial to delete only the verified ones."
            )
        if args.dry_run:
            log.info("DRY RUN: nothing was deleted.")
            return 0

        deletions = args.deletions or f"{args.plan}.deleted.csv"
        with open(deletions, "a", newline="") as fh:
            writer = csv.writer(fh)
            if fh.tell() == 0:
                writer.writerow(["deleted_source_key", "kind", "content_kept_at", "size", "etag"])
            log.info("Deleting sources of copied objects (record: %s)", deletions)
            budget = args.max_objects
            copied = delete_copied_sources(session, args.bucket, db, writer, fh, args.workers, budget)
            budget = None if budget is None else budget - copied
            log.info("Deleting duplicates")
            dropped, skipped = delete_duplicates(session, args.bucket, db, writer, fh, args.workers, budget)
            budget = None if budget is None else budget - dropped
            log.info("Deleting junk files")
            junk = delete_junk(session, args.bucket, db, writer, fh, budget, args.workers)
        log.info(
            "=== Deleted: %d copied sources, %d duplicates (%d skipped), %d junk ===", copied, dropped, skipped, junk
        )
        if skipped:
            log.warning("%d duplicates were NOT deleted because their kept copy could not be confirmed.", skipped)
    except MigrationPlanError as e:  # includes MigrationStoppedError and MigrationStateError
        log.error("%s", e)
        db.close()
        return 1
    except KeyboardInterrupt:
        log.warning("Interrupted. Progress is saved; rerun the same command to resume.")
        db.close()
        return 130
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
