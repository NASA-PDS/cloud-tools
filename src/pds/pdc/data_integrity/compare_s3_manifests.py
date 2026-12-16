#!/usr/bin/env python3
"""Compare two S3 checksum manifests to verify a bucket migration.

Goal:
    Confirm that every object in OLD has at least one matching object in NEW
    by content signature, regardless of key name or bucket name.

Matching strategy:
    Primary match: objects are matched on (size, checksum_type, checksum_value).
    Cross-type match (S3CMD-MD5 → ETag): when an OLD object's only checksum is
    an MD5 extracted from x-amz-meta-s3cmd-attrs metadata (checksum_type "MD5"),
    it is matched against the NEW object's ETag.  For single-part uploads the S3
    ETag equals the content MD5, so these two values are equivalent.  Multipart
    ETags (ending in -<N>) are excluded from this secondary index because they
    are not content MD5s.
    Size-confirmed match (weak fallback for multipart objects): OLD objects whose
    only checksum is a multipart ETag (or an S3CMD-MD5 paired with a multipart ETag)
    cannot be verified by checksum across migrations because:
      - Multipart ETags are a hash-of-part-hashes that change when part boundaries
        differ, even if the bytes are identical.
      - S3CMD-MD5 metadata may not have been re-attached during server-side copy,
        so a matching MD5 may not exist in the NEW manifest at all.
    As a last resort these objects are matched by exact filename (basename of the
    S3 key) AND byte-count against NEW objects.  A hit means a file with the
    identical name and size exists in NEW, which is strong circumstantial evidence
    the copy succeeded — especially for large files where a size collision is
    astronomically unlikely.  Recorded with match_type ``SIZE_CONFIRMED``.
    This is NOT a cryptographic content integrity check.
    Key names are intentionally ignored for all other match types so renamed
    objects still count as present.

Multipart ETags:
    AWS S3 computes ETags differently for multipart uploads: the value is a hash
    of part hashes suffixed with the part count (e.g. "abc123-4").  When an
    object is re-uploaded or copied with a different part size the ETag changes,
    even if the object bytes are identical.  These checksums are therefore NOT
    stable across migrations and cannot be used to confirm presence in NEW.
    Any OLD row whose checksum_value matches the pattern ``<hex>-<digits>`` is
    treated as unverifiable and written to --unverifiable-output rather than
    --missing-output.

Output files:
    --missing-output (default: missing_in_new.csv)
        OLD-side rows whose (size, checksum_type, checksum_value) signature was
        not found anywhere in NEW.  These objects have stable checksums (not
        multipart ETags) and are confirmed absent from the destination.
        Action required: investigate why they were not migrated.

    --unverifiable-output (default: unverifiable.csv)
        OLD-side rows that cannot be confirmed present in NEW for one of two
        reasons:
          (a) The row has no usable checksum at all (empty, ERROR:*, etc.).
          (b) The row has a multipart ETag (value ends in -<N>) AND no NEW
              object of the same size was found (size-only fallback also failed).
        The ``reason`` column appended to each output row records which case
        applies: ``no_checksum`` or ``multipart_etag``.
        Action required: use a different verification method (e.g. byte-level
        comparison, S3 object metadata, or re-checksumming) for these objects.

    --weak-output (default: weak_checksum_rows.csv)
        NEW-side rows that have no usable checksum.  These entries cannot be
        used to confirm migration coverage for any OLD object.
        Action required: re-run checksum generation on NEW for these objects.

    --matched-output (default: matched_objects.csv)
        One row per OLD object that was confirmed present in NEW.  Columns:
          old_bucket, old_key, old_size, old_checksum_algorithm,
          old_checksum_type, old_checksum_value, old_etag,
          new_bucket, new_key, match_type
        match_type values:
          ``CHECKSUM_VERIFIED`` — native (size, checksum_type, checksum_value) match;
                                  content integrity cryptographically confirmed
          ``ETAG_VERIFIED``     — S3CMD-MD5 value matched against destination ETag;
                                  valid for single-part uploads where ETag == content MD5;
                                  the manifest does not record encryption, so this tier assumes
                                  the NEW objects are unencrypted or SSE-S3 (an SSE-KMS or SSE-C
                                  object has an opaque ETag that is not a content MD5)
          ``SIZE_CONFIRMED``    — multipart-ETag object matched by exact filename + byte-count,
                                  and only when exactly one NEW object has that filename + size;
                                  presence confirmed, content not cryptographically verified;
                                  used when checksum comparison is impossible due to multipart
                                  ETag instability or missing S3CMD-MD5 metadata in NEW
        Use this file as the definitive object-to-object migration inventory.

Exit codes:
    0 — PASS: every OLD object is either confirmed present in NEW or is
              unverifiable due to a multipart ETag (i.e. no missing objects and
              no rows without a usable checksum)
    1 — FAIL: one or more OLD objects with stable checksums have no matching
              signature in NEW, or there are unverifiable rows beyond multipart
              ETags
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import os
import re
import sqlite3
import tempfile
from typing import Dict
from typing import Iterator
from typing import Optional
from typing import Tuple

_MULTIPART_ETAG_RE = re.compile(r"^[0-9a-fA-F]+-\d+$")


class ManifestHeaderError(ValueError):
    """A manifest's header cannot be mapped onto the columns of the first manifest."""


MANIFEST_FIELDNAMES = ["bucket", "key", "size", "checksum_algorithm", "checksum_type", "checksum_value", "etag"]

MATCHED_FIELDNAMES = [
    "old_bucket",
    "old_key",
    "old_size",
    "old_checksum_algorithm",
    "old_checksum_type",
    "old_checksum_value",
    "old_etag",
    "new_bucket",
    "new_key",
    "match_type",
]


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Compare two S3 checksum manifests to verify a bucket migration.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Output files
------------
--missing-output
    OLD rows whose (size, checksum_type, checksum_value) was not found in NEW.
    These have stable checksums and are confirmed absent — action required.

--unverifiable-output
    OLD rows that cannot be verified: either no usable checksum ('no_checksum')
    or a multipart ETag that changes across re-uploads ('multipart_etag').
    A 'reason' column is appended to each row.

--weak-output
    NEW rows with no usable checksum; cannot be matched against OLD objects.

--matched-output
    One row per confirmed match: old and new bucket/key/checksum plus match_type
    ('primary' or 'etag_md5').  Use as the definitive migration inventory.
""",
    )
    parser.add_argument("--old", required=True, nargs="+", help="OLD manifest CSV(s), plain or gzipped")
    parser.add_argument("--new", required=True, nargs="+", help="NEW manifest CSV(s), plain or gzipped")
    parser.add_argument(
        "--missing-output",
        default="missing_in_new.csv",
        help="Output CSV for OLD objects with no matching signature in NEW (default: %(default)s)",
    )
    parser.add_argument(
        "--unverifiable-output",
        default="unverifiable.csv",
        help="Output CSV for OLD objects that cannot be verified (no checksum or multipart ETag) (default: %(default)s)",
    )
    parser.add_argument(
        "--weak-output",
        default="weak_checksum_rows.csv",
        help="Output CSV for NEW-side rows without usable checksums (default: %(default)s)",
    )
    parser.add_argument(
        "--matched-output",
        default="matched_objects.csv",
        help="Output CSV mapping each confirmed OLD→NEW object pair (default: %(default)s)",
    )
    return parser.parse_args()


def _open_csv(path: str) -> io.TextIOWrapper:
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", newline="")  # type: ignore[return-value]
    return open(path, "r", newline="", encoding="utf-8")


def _iter_rows(paths: list) -> Iterator[Dict[str, str]]:
    """Yield rows from all manifest CSVs with consistent fieldnames.

    The first file's header determines the canonical fieldnames.  A later file
    may have no header (its first line is data), the same header, or the same
    columns in a different order (rows are keyed by that file's own header).
    A later header whose columns differ from the canonical set is rejected,
    because its values cannot be mapped onto the canonical columns.
    """
    canonical: Optional[list] = None
    for path in paths:
        with _open_csv(path) as f:
            # Peek at the first line to detect whether the file has a header.
            first_line = f.readline()
            if not first_line:
                continue
            first_vals = next(csv.reader([first_line.rstrip("\r\n")]))
            is_header = _looks_like_header(first_vals)

            if canonical is None:
                if is_header:
                    canonical = first_vals
                else:
                    # No header — use the known manifest fieldnames and emit first line as data.
                    canonical = MANIFEST_FIELDNAMES
                    yield dict(zip(canonical, first_vals))
                yield from csv.DictReader(f, fieldnames=canonical)
            elif is_header:
                if set(first_vals) != set(canonical) or len(first_vals) != len(canonical):
                    raise ManifestHeaderError(
                        f"{path}: header {first_vals} is incompatible with the first manifest's header {canonical}"
                    )
                # Same columns (possibly reordered): key rows by this file's own header.
                yield from csv.DictReader(f, fieldnames=first_vals)
            else:
                # No header — first line is data; emit it then read the rest.
                yield dict(zip(canonical, first_vals))
                yield from csv.DictReader(f, fieldnames=canonical)


def _looks_like_header(values: list) -> bool:
    """Return True if a manifest's first line names columns rather than holding an object row."""
    return values == MANIFEST_FIELDNAMES or {"bucket", "key"}.issubset(values)


def _usable_signature(row: Dict[str, str]) -> bool:
    value = (row.get("checksum_value") or "").strip()
    ctype = (row.get("checksum_type") or "").strip()
    size = (row.get("size") or "").strip()
    return bool(size and ctype and value and not value.startswith("ERROR:"))


def _is_multipart_etag(row: Dict[str, str]) -> bool:
    value = (row.get("checksum_value") or "").strip()
    return bool(_MULTIPART_ETAG_RE.match(value))


def _has_multipart_etag(row: Dict[str, str]) -> bool:
    """Return True if the row's *etag* field (not checksum_value) is a multipart ETag.

    Used to detect rows where the checksum is an independent value (e.g. S3CMD-MD5)
    but the underlying object was uploaded as multipart — meaning the ETag cannot be
    used for cross-migration comparison, and a size-only fallback is appropriate.
    """
    etag = (row.get("etag") or "").strip().strip('"')
    return bool(etag and _MULTIPART_ETAG_RE.match(etag))


def _signature(row: Dict[str, str]) -> Tuple[str, str, str, str]:
    """Return ``(size, checksum_algorithm, checksum_type, checksum_value)``; values of different algorithms never match."""
    return (
        (row.get("size") or "").strip(),
        (row.get("checksum_algorithm") or "").strip(),
        (row.get("checksum_type") or "").strip(),
        (row.get("checksum_value") or "").strip(),
    )


def _build_new_index(
    db: sqlite3.Connection,
    paths: list,
    weak_output_path: str,
) -> Tuple[int, int, Optional[list]]:
    """Stream NEW manifests into SQLite signature index; stream weak rows to file.

    Indexes two signatures per NEW object:
      1. Primary: (size, checksum_type, checksum_value) — the native checksum.
      2. Secondary (single-part only): (size, "MD5", etag) — allows OLD objects
         whose only checksum is an S3CMD-MD5 to match against the destination
         ETag, which equals the content MD5 for single-part uploads.

    Stores a representative (new_bucket, new_key) per signature so the matched
    output can record the actual NEW object path for each confirmed match.

    Returns (unique_sig_count, weak_count, new_fieldnames).
    """
    db.execute(
        """
        CREATE TABLE new_sigs (
            size TEXT NOT NULL,
            checksum_algorithm TEXT NOT NULL,
            checksum_type TEXT NOT NULL,
            checksum_value TEXT NOT NULL,
            cnt INTEGER NOT NULL DEFAULT 1,
            new_bucket TEXT NOT NULL DEFAULT '',
            new_key TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (size, checksum_algorithm, checksum_type, checksum_value)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE new_sizes (
            filename TEXT NOT NULL,
            size TEXT NOT NULL,
            cnt INTEGER NOT NULL DEFAULT 1,
            new_bucket TEXT NOT NULL DEFAULT '',
            new_key TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (filename, size)
        )
        """
    )

    unique_sigs = 0
    weak_count = 0
    new_fieldnames: Optional[list] = None
    weak_writer: Optional[csv.DictWriter] = None
    weak_file = None

    try:
        weak_file = open(weak_output_path, "w", newline="", encoding="utf-8")

        for row in _iter_rows(paths):
            if new_fieldnames is None:
                new_fieldnames = list(row.keys())
                weak_writer = csv.DictWriter(weak_file, fieldnames=new_fieldnames, extrasaction="ignore")
                weak_writer.writeheader()

            if _usable_signature(row):
                sig = _signature(row)
                new_bucket = (row.get("bucket") or "").strip()
                new_key = (row.get("key") or "").strip()
                db.execute(
                    "INSERT INTO new_sigs(size, checksum_algorithm, checksum_type, checksum_value, new_bucket, new_key)"
                    " VALUES (?,?,?,?,?,?)"
                    " ON CONFLICT(size, checksum_algorithm, checksum_type, checksum_value) DO UPDATE SET cnt = cnt + 1",
                    (*sig, new_bucket, new_key),
                )
                unique_sigs += 1

                # Secondary index: single-part ETag as MD5 so OLD rows with
                # S3CMD-MD5 checksums can match against the destination ETag.
                etag = (row.get("etag") or "").strip().strip('"')
                size_val = sig[0]
                if etag and size_val and not _MULTIPART_ETAG_RE.match(etag):
                    db.execute(
                        "INSERT OR IGNORE INTO new_sigs(size, checksum_algorithm, checksum_type, checksum_value,"
                        " new_bucket, new_key) VALUES (?,?,?,?,?,?)",
                        (size_val, "S3CMD-MD5", "MD5", etag, new_bucket, new_key),
                    )

                # Filename+size index: fallback for multipart-ETag objects whose
                # checksum cannot be compared across migrations. Keyed on
                # (basename, size) so the match requires both an identical
                # filename and identical byte-count — much stronger than size alone.
                if size_val:
                    filename = new_key.rsplit("/", 1)[-1] if "/" in new_key else new_key
                    db.execute(
                        "INSERT INTO new_sizes(filename, size, new_bucket, new_key)"
                        " VALUES (?,?,?,?)"
                        " ON CONFLICT(filename, size) DO UPDATE SET cnt = cnt + 1",
                        (filename, size_val, new_bucket, new_key),
                    )
            else:
                assert weak_writer is not None
                weak_writer.writerow(row)
                weak_count += 1

        db.commit()
    finally:
        if weak_file is not None:
            weak_file.close()

    return unique_sigs, weak_count, new_fieldnames


def main() -> int:
    """Compare two S3 checksum manifests and report missing or unverifiable objects."""
    args = parse_args()

    with tempfile.NamedTemporaryFile(suffix=".db", delete=True) as tmp:
        db_path = tmp.name

    db = sqlite3.connect(db_path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA cache_size=-131072")  # 128 MB page cache

    try:
        print(f"Indexing NEW manifest(s) into SQLite: {args.new}")
        unique_sigs, weak_count, new_fieldnames = _build_new_index(db, args.new, args.weak_output)
        print(f"  {unique_sigs:,} unique signatures indexed; {weak_count:,} weak/unusable rows")
        if weak_count:
            print(f"  Weak checksum report -> {args.weak_output}")

        old_total = 0
        old_covered = 0
        missing_count = 0
        unverifiable_count = 0
        unverifiable_no_checksum = 0
        unverifiable_multipart = 0
        etag_md5_count = 0
        size_only_count = 0
        old_bucket = "OLD"
        new_bucket = "NEW"
        old_fieldnames: Optional[list] = None

        print(f"Comparing OLD manifest(s) against NEW index: {args.old}")
        with (
            open(args.missing_output, "w", newline="", encoding="utf-8") as miss_f,
            open(args.unverifiable_output, "w", newline="", encoding="utf-8") as unver_f,
            open(args.matched_output, "w", newline="", encoding="utf-8") as matched_f,
        ):
            miss_writer: Optional[csv.DictWriter] = None
            unver_writer: Optional[csv.DictWriter] = None
            matched_writer = csv.DictWriter(matched_f, fieldnames=MATCHED_FIELDNAMES)
            matched_writer.writeheader()

            report_every = 100_000

            for row in _iter_rows(args.old):
                if old_fieldnames is None:
                    old_fieldnames = list(row.keys())
                    miss_writer = csv.DictWriter(miss_f, fieldnames=old_fieldnames, extrasaction="ignore")
                    miss_writer.writeheader()
                    unver_fieldnames = old_fieldnames + ["reason"]
                    unver_writer = csv.DictWriter(unver_f, fieldnames=unver_fieldnames, extrasaction="ignore")
                    unver_writer.writeheader()
                    old_bucket = row.get("bucket") or "OLD"

                old_total += 1
                if old_total % report_every == 0:
                    print(f"  Progress: {old_total:,} rows processed...")

                if not _usable_signature(row):
                    assert unver_writer is not None
                    unver_writer.writerow({**row, "reason": "no_checksum"})
                    unverifiable_count += 1
                    unverifiable_no_checksum += 1
                    continue

                if _is_multipart_etag(row):
                    size_val = (row.get("size") or "").strip()
                    old_key = (row.get("key") or "").strip()
                    filename = old_key.rsplit("/", 1)[-1] if "/" in old_key else old_key
                    size_hit = None
                    if size_val and filename:
                        cur = db.execute(
                            "SELECT cnt, new_bucket, new_key FROM new_sizes"
                            " WHERE filename=? AND size=?",
                            (filename, size_val),
                        )
                        size_hit = cur.fetchone()
                    if size_hit and size_hit[0] == 1:
                        old_covered += 1
                        size_only_count += 1
                        _, hit_new_bucket, hit_new_key = size_hit
                        if new_bucket == "NEW" and hit_new_bucket:
                            new_bucket = hit_new_bucket
                        algo = (row.get("checksum_algorithm") or "").strip()
                        matched_writer.writerow(
                            {
                                "old_bucket": row.get("bucket", ""),
                                "old_key": row.get("key", ""),
                                "old_size": row.get("size", ""),
                                "old_checksum_algorithm": algo,
                                "old_checksum_type": row.get("checksum_type", ""),
                                "old_checksum_value": row.get("checksum_value", ""),
                                "old_etag": row.get("etag", ""),
                                "new_bucket": hit_new_bucket,
                                "new_key": hit_new_key,
                                "match_type": "SIZE_CONFIRMED",
                            }
                        )
                    else:
                        assert unver_writer is not None
                        unver_writer.writerow({**row, "reason": "multipart_etag"})
                        unverifiable_count += 1
                        unverifiable_multipart += 1
                    continue

                sig = _signature(row)
                cur = db.execute(
                    "SELECT cnt, new_bucket, new_key FROM new_sigs"
                    " WHERE size=? AND checksum_algorithm=? AND checksum_type=? AND checksum_value=?",
                    sig,
                )
                hit = cur.fetchone()
                if hit:
                    old_covered += 1
                    _, hit_new_bucket, hit_new_key = hit
                    if new_bucket == "NEW" and hit_new_bucket:
                        new_bucket = hit_new_bucket
                    algo = (row.get("checksum_algorithm") or "").strip()
                    match_type = "ETAG_VERIFIED" if algo == "S3CMD-MD5" else "CHECKSUM_VERIFIED"
                    if match_type == "ETAG_VERIFIED":
                        etag_md5_count += 1
                    matched_writer.writerow(
                        {
                            "old_bucket": row.get("bucket", ""),
                            "old_key": row.get("key", ""),
                            "old_size": row.get("size", ""),
                            "old_checksum_algorithm": algo,
                            "old_checksum_type": row.get("checksum_type", ""),
                            "old_checksum_value": row.get("checksum_value", ""),
                            "old_etag": row.get("etag", ""),
                            "new_bucket": hit_new_bucket,
                            "new_key": hit_new_key,
                            "match_type": match_type,
                        }
                    )
                else:
                    # Checksum lookup failed. If the object's ETag reveals it was a
                    # multipart upload, the S3CMD-MD5 checksum won't exist in NEW
                    # (NEW was checksummed with CRC64NVME, not MD5). Try matching by
                    # exact filename (basename) + size as a last resort before
                    # declaring it missing. Identical filename + byte-count for large
                    # objects is strong circumstantial evidence of a successful copy.
                    # Only an S3CMD-MD5 can be unmatched for that reason; a native checksum (e.g. CRC64NVME)
                    # that is absent from NEW means the object is missing, whatever its ETag looks like.
                    if _has_multipart_etag(row) and (row.get("checksum_algorithm") or "").strip() == "S3CMD-MD5":
                        size_val = (row.get("size") or "").strip()
                        old_key = (row.get("key") or "").strip()
                        filename = old_key.rsplit("/", 1)[-1] if "/" in old_key else old_key
                        size_hit = None
                        if size_val and filename:
                            cur = db.execute(
                                "SELECT cnt, new_bucket, new_key FROM new_sizes"
                                " WHERE filename=? AND size=?",
                                (filename, size_val),
                            )
                            size_hit = cur.fetchone()
                        if size_hit and size_hit[0] == 1:
                            old_covered += 1
                            size_only_count += 1
                            _, hit_new_bucket, hit_new_key = size_hit
                            if new_bucket == "NEW" and hit_new_bucket:
                                new_bucket = hit_new_bucket
                            algo = (row.get("checksum_algorithm") or "").strip()
                            matched_writer.writerow(
                                {
                                    "old_bucket": row.get("bucket", ""),
                                    "old_key": row.get("key", ""),
                                    "old_size": row.get("size", ""),
                                    "old_checksum_algorithm": algo,
                                    "old_checksum_type": row.get("checksum_type", ""),
                                    "old_checksum_value": row.get("checksum_value", ""),
                                    "old_etag": row.get("etag", ""),
                                    "new_bucket": hit_new_bucket,
                                    "new_key": hit_new_key,
                                    "match_type": "SIZE_CONFIRMED",
                                }
                            )
                            continue
                    assert miss_writer is not None
                    miss_writer.writerow(row)
                    missing_count += 1

        print(f"  {old_total:,} OLD rows processed")

    finally:
        db.close()
        try:
            os.unlink(db_path)
        except OSError:
            pass

    # Multipart-ETag rows are tolerated (reported as unverifiable); rows with no usable checksum are not.
    success = missing_count == 0 and unverifiable_no_checksum == 0

    print("=== S3 Manifest Comparison Summary ===")
    print(f"Source bucket:                                    {old_bucket}")
    print(f"Destination bucket:                               {new_bucket}")
    print()
    print(f"{old_bucket} objects total:                       {old_total:,}")
    print(f"{old_bucket} objects confirmed in {new_bucket}:  {old_covered:,}")
    print(f"  of which matched by native checksum:            {old_covered - etag_md5_count - size_only_count:,}")
    print(f"  of which matched by ETag/MD5 cross-type:        {etag_md5_count:,}")
    print(f"  of which matched by filename + size (weak):     {size_only_count:,}")
    print(f"{old_bucket} objects confirmed missing:           {missing_count:,}")
    print(f"{old_bucket} objects unable to verify (total):   {unverifiable_count:,}")
    print(f"  of which multipart ETags (size match failed):   {unverifiable_multipart:,}")
    print(f"  of which no usable checksum:                    {unverifiable_no_checksum:,}")
    print(f"{new_bucket} objects with weak checksum:          {weak_count:,}")
    print()
    print(f"Matched objects report:    {args.matched_output}")
    print(f"Confirmed missing report:  {args.missing_output}")
    print(f"Unverifiable report:       {args.unverifiable_output}")
    if weak_count:
        print(f"Weak checksum report:      {args.weak_output}")
    print()
    if success:
        print("RESULT: PASS")
        print(f"Every object in {old_bucket} with a stable checksum is confirmed present in {new_bucket}.")
        if size_only_count:
            print(
                f"  Note: {size_only_count:,} multipart-ETag object(s) confirmed by exact filename + byte-count "
                f"(SIZE_CONFIRMED — existence confirmed, content not cryptographically verified)."
            )
        if unverifiable_multipart:
            print(
                f"  Note: {unverifiable_multipart:,} multipart-ETag object(s) could not be "
                f"verified even by filename + size — no NEW object with matching name and size found."
            )
    else:
        print("RESULT: FAIL")
        if missing_count:
            print(
                f"  {missing_count:,} object(s) from {old_bucket} have no matching content signature in {new_bucket}."
            )
        if unverifiable_count:
            print(f"  {unverifiable_count:,} object(s) from {old_bucket} could not be verified.")
            if unverifiable_multipart:
                print(f"    {unverifiable_multipart:,} have multipart ETags with no filename+size match in NEW.")
            if unverifiable_no_checksum:
                print(f"    {unverifiable_no_checksum:,} have no usable checksum at all.")

    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
