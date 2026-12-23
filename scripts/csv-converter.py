#!/usr/bin/env python3
"""Convert raw S3 Inventory CSV.gz files into one normalized checksum-manifest CSV.gz.

Usage:
    csv-converter.py --input-glob 'inventories/raw/**/*.csv.gz' --output-file normalized.csv.gz
"""

import argparse
import csv
import glob
import gzip
import os
from pathlib import Path

HEADER = [
    "bucket",
    "key",
    "size",
    "checksum_algorithm",
    "checksum_type",
    "checksum_value",
    "etag",
]


DEFAULT_FIELDS = "Bucket,Key,Size,LastModifiedDate,ETag"


def iter_input_files(patterns):
    """Yield every file matching any of the glob patterns."""
    for pattern in patterns:
        for path in glob.glob(pattern, recursive=True):
            yield path


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--input-glob",
        action="append",
        required=True,
        help="Glob for raw S3 Inventory CSV.gz files (recursive; repeat for several globs).",
    )
    parser.add_argument("--output-file", required=True, help="Path of the normalized gzipped CSV to write.")
    parser.add_argument(
        "--fields",
        default=DEFAULT_FIELDS,
        help=(
            "Comma-separated column names of the raw inventory files, in file order (the fileSchema of the "
            f"inventory manifest.json). Must include Bucket, Key, Size and ETag. Default: {DEFAULT_FIELDS}"
        ),
    )
    return parser.parse_args()


def field_positions(fields):
    """Return the column index of bucket, key, size and etag from a comma-separated inventory schema."""
    names = [f.strip().lower() for f in fields.split(",")]
    positions = {}
    for wanted, name in (("bucket", "bucket"), ("key", "key"), ("size", "size"), ("etag", "etag")):
        if name not in names:
            raise SystemExit(f"--fields must include {name!r}; got: {fields}")
        positions[wanted] = names.index(name)
    return positions


def main():
    """Normalize the raw inventory files into one manifest."""
    args = parse_args()
    input_files = list(iter_input_files(args.input_glob))
    if not input_files:
        raise SystemExit("No input files found.")

    Path(os.path.dirname(args.output_file) or ".").mkdir(parents=True, exist_ok=True)

    positions = field_positions(args.fields)
    rows_written = 0

    with gzip.open(args.output_file, "wt", newline="", encoding="utf-8") as out_f:
        writer = csv.writer(out_f, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(HEADER)

        for input_file in input_files:
            with gzip.open(input_file, "rt", newline="", encoding="utf-8") as in_f:
                reader = csv.reader(in_f)

                for row in reader:
                    if not row:
                        continue

                    # Skip header rows if present
                    if row[0] == "Bucket" or row[0] == "bucket":
                        continue

                    try:
                        bucket = row[positions["bucket"]]
                        key = row[positions["key"]]
                        size = row[positions["size"]]
                        etag = row[positions["etag"]]
                    except IndexError:
                        raise ValueError(f"Unexpected row shape in {input_file}: {row}")

                    if not etag:
                        continue

                    writer.writerow(
                        [
                            bucket,
                            key,
                            size,
                            # S3 Inventory does not say whether an ETag is a content hash (SSE-KMS and SSE-C
                            # ETags are opaque), so it is not promoted to a checksum: only the etag column
                            # is filled, and such rows never match on the checksum tier.
                            "",
                            "",
                            "",
                            etag,
                        ]
                    )
                    rows_written += 1

    print(f"Wrote {rows_written} rows to {args.output_file}")


if __name__ == "__main__":
    main()
