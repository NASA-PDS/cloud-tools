# Planetary Data Cloud Tools

Tools and utility scripts for accessing and managing Planetary Data Cloud (PDC) resources.


## User Quickstart

Install with:

    pip install pds.cloud-tools


## S3 Download (`pdc-s3-download`)

Downloads objects from an S3 bucket matching a given prefix to a local directory, preserving the key structure as a directory tree.

### Basic usage

```bash
pdc-s3-download \
  --source-profile my-aws-profile \
  --source-bucket my-bucket \
  --source-prefix path/to/objects/ \
  --local-dest-dir ./downloads
```

`--source-profile` and `--source-bucket` can also be supplied via the `AWS_PROFILE` and `AWS_BUCKET` environment variables.

### Filtering by last-modified time

Use `--start-datetime` and/or `--end-datetime` to restrict downloads to objects last modified within a time range. All datetimes are UTC. Accepted formats: `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SS`.

| Arguments provided | Behavior |
|--------------------|----------|
| `--start-datetime` only | Download objects modified from start to now |
| `--end-datetime` only | Download objects modified up to end |
| Both | Download objects modified within [start, end] |
| Neither | Download all matching objects |

```bash
# Download only objects modified in January 2025
pdc-s3-download \
  --source-profile my-aws-profile \
  --source-bucket my-bucket \
  --source-prefix path/to/objects/ \
  --local-dest-dir ./downloads \
  --start-datetime 2025-01-01 \
  --end-datetime 2025-02-01

# Download everything modified since a specific timestamp
pdc-s3-download \
  --source-profile my-aws-profile \
  --source-bucket my-bucket \
  --source-prefix path/to/objects/ \
  --local-dest-dir ./downloads \
  --start-datetime 2025-06-15T12:00:00
```


## Data Integrity Verification (S3 Bucket Migration)

Use these two tools to verify that every object in an OLD S3 bucket has a matching copy in a NEW bucket — by content (size + checksum), not just by key name.

### Overview

| Command | Purpose |
|---------|---------|
| `pdc-build-checksum-manifest` | Generate a CSV manifest of every object in a bucket with its checksum, size, and ETag |
| `pdc-compare-manifests` | Compare two manifests and report any OLD objects not represented in NEW |

### AWS Credentials Setup

The scripts use standard boto3 credential resolution. Options, in order of preference:

**Named profile** (recommended):

```ini
# ~/.aws/credentials
[old-account]
aws_access_key_id = AKIA...
aws_secret_access_key = ...

[new-account]
aws_access_key_id = AKIA...
aws_secret_access_key = ...
```

**IAM role assumption** (for cross-account access without long-lived keys):

```ini
# ~/.aws/config
[profile new-account]
role_arn = arn:aws:iam::123456789012:role/DataMigrationRole
source_profile = old-account
region = us-west-2
```

**Environment variables** (for CI/automation):

```bash
export AWS_ACCESS_KEY_ID=...
export AWS_SECRET_ACCESS_KEY=...
export AWS_SESSION_TOKEN=...   # required when using temporary credentials
```

**Minimum required IAM permissions** for each bucket:

```json
{
  "Effect": "Allow",
  "Action": [
    "s3:ListBucket",
    "s3:GetObject",
    "s3:GetObjectAttributes"
  ],
  "Resource": [
    "arn:aws:s3:::your-bucket-name",
    "arn:aws:s3:::your-bucket-name/*"
  ]
}
```

### Step-by-Step Workflow

**Step 1 — Generate the OLD bucket manifest:**

```bash
pdc-build-checksum-manifest \
  --bucket old-bucket-name \
  --output old_manifest.csv \
  --profile old-account \
  --region us-west-2
```

**Step 2 — Generate the NEW bucket manifest:**

```bash
pdc-build-checksum-manifest \
  --bucket new-bucket-name \
  --output new_manifest.csv \
  --profile new-account \
  --region us-west-2
```

**Step 3 — Compare the manifests:**

```bash
pdc-compare-manifests \
  --old old_manifest.csv \
  --new new_manifest.csv \
  --missing-output missing_in_new.csv \
  --weak-output weak_checksums.csv
```

The comparison exits with code `0` (PASS) if every OLD object has a matching content signature in NEW, or `1` (FAIL) if any are missing.

Sample output:

```
=== S3 Manifest Comparison Summary ===
OLD objects total:               4823901
OLD objects covered by NEW:      4823901
OLD objects missing in NEW:      0
OLD objects with weak checksum:  142
Missing report:                  missing_in_new.csv
Weak rows report:                weak_checksums.csv

RESULT: PASS
Every OLD object has at least one matching content signature in NEW.
```

### Handling Buckets with Millions of Objects

Manifest generation uses the `list_objects_v2` paginator, which pages through arbitrarily large buckets automatically — there is no per-bucket size limit. Progress is printed to stderr every 1,000 objects.

The comparison step streams both manifests and keeps an index of the NEW manifest in a temporary SQLite database on disk, so memory use stays small. For very large buckets (tens of millions of objects), ensure the temporary directory has enough free disk space.

### Resuming After a Failure

If manifest generation is interrupted (timeout, credential expiry, network error), resume by passing the partial output file as `--resume-from`. Both `--output` and `--resume-from` must point to the same file:

```bash
# Initial run (interrupted):
pdc-build-checksum-manifest \
  --bucket old-bucket-name \
  --output old_manifest.csv \
  --profile old-account

# Resume run — pass the same file to both flags:
pdc-build-checksum-manifest \
  --bucket old-bucket-name \
  --output old_manifest.csv \
  --resume-from old_manifest.csv \
  --profile old-account
```

The resume run appends new rows to the existing CSV and skips any key already recorded in it.

### Understanding the Output Files

**`missing_in_new.csv`** — OLD objects not found in NEW, with a `reason` column:

| Reason | Meaning |
|--------|---------|
| `NO_MATCHING_SIGNATURE_IN_NEW` | Object content (size + checksum) not present in NEW |
| `NO_USABLE_CHECKSUM` | Object has no stored checksum; cannot verify by content signature |

**`weak_checksums.csv`** — rows from either manifest lacking a usable checksum. This occurs when objects were uploaded without `--checksum-algorithm`. These objects cannot be verified by content signature alone.

### Limitations

- Checksums are only present if they were stored at upload time. Objects copied with `aws s3 cp` without `--checksum-algorithm` will have no checksum and appear in the weak-checksum report.
- Matching is by content signature `(size, checksum_type, checksum_value)`, not by key. An object that was renamed or moved but has identical content will be counted as covered.


## Prefix Migration (`PDS4/` to `pds4/`)

These tools rename every object under `PDS4/` to `pds4/` and consolidate each family of versioned prefixes (for example `MAVEN`, `MAVEN11` ... `MAVEN43`) into a single prefix. Copies happen inside the bucket (server side), every copy is verified, and the sources are deleted only afterwards.

| Command | Purpose |
|---------|---------|
| `pdc-plan-prefix-migration` | Read-only. Lists the objects and writes a plan CSV that says what happens to each one |
| `pdc-execute-prefix-migration` | Copies the objects in a plan to their new keys, then verifies each copy |
| `pdc-delete-migrated-sources` | Deletes the source objects whose content is safely kept elsewhere |

The commands are registered by the package install; `python3 -m pds.pdc.migration.<module>` works as well (`plan_prefix_migration`, `execute_prefix_migration`, `delete_migrated_sources`).

### What happens to each object

A *family* is a base prefix plus its numbered or `v<N>` prefixes (`MAVEN`, `InSight`, `Mars2020`, `juno_jiram_bundle` ...). A prefix that is not part of a family is only renamed from `PDS4/` to `pds4/`.

| Action | Meaning |
|--------|---------|
| `MOVE` | Copied to `pds4/<family>/<path>`. The newest version of a key, or an object nothing else collides with |
| `RENAME` | An older version with a different PDS4 `version_id`, kept beside the newest as `<name>_v<version_id>.<ext>` |
| `GARBAGE` | Copied to `potential-garbage/<prefix>/<path>`: older versions with the same `version_id` as the newest (in-place updates) and directories set aside for review |
| `SUPERSEDE` | Copied to `pds4/superseded/<prefix>/<path>`: an older version with no label or no `version_id`, or one whose renamed key is taken |
| `DROP` | Byte-identical to an object that is kept; the source is deleted and nothing is copied |
| `JUNK` | `.DS_Store`, `._*` and `.*.swp` files; the source is deleted and nothing is copied |
| `REVIEW` | Colliding objects with no `mtime`, whose label could not be read, or whose `pds4/superseded/` key is already used by another object; written to the review CSV and left untouched |

When several objects map to the same new key, the newest one wins. "Newest" is the `mtime` in the `s3cmd-attrs` user metadata, never the S3 last-modified time. Two objects are identical only when their sizes match and their CRC64NVME checksum, s3cmd md5 or single-part ETag agrees. An ETag counts only when a HEAD shows the object is unencrypted or uses SSE-S3: the ETag of an SSE-KMS or SSE-C object is not a hash of its bytes. Older versions are classified by the `<version_id>` in the object's PDS4 label: the object itself for an `.xml` file, the same-named `.xml` for a data file, or a label in the same directory whose `<file_name>` names the file.

### Workflow

```bash
BUCKET="<your-bucket>"
AWS_PROFILE_NAME="<your-aws-profile>"
FAMILY="<family-name>"
WORKDIR="<a-folder-with-free-space>"
PLAN="${WORKDIR}/plan_${FAMILY}.csv"

# 1. Plan (read-only). Writes ${PLAN}, ${PLAN%.csv}_review.csv and ${PLAN}.db
pdc-plan-prefix-migration --bucket "${BUCKET}" --profile "${AWS_PROFILE_NAME}" --family "${FAMILY}" --output "${PLAN}"

# 2. Look at what would be copied (writes nothing), then copy and verify
pdc-execute-prefix-migration --bucket "${BUCKET}" --profile "${AWS_PROFILE_NAME}" --plan "${PLAN}" --dry-run
pdc-execute-prefix-migration --bucket "${BUCKET}" --profile "${AWS_PROFILE_NAME}" --plan "${PLAN}" --execute

# 3. Look at what would be deleted, delete a small slice, then the rest
pdc-delete-migrated-sources --bucket "${BUCKET}" --profile "${AWS_PROFILE_NAME}" --plan "${PLAN}" --dry-run
pdc-delete-migrated-sources --bucket "${BUCKET}" --profile "${AWS_PROFILE_NAME}" --plan "${PLAN}" --execute --max-objects 1000
pdc-delete-migrated-sources --bucket "${BUCKET}" --profile "${AWS_PROFILE_NAME}" --plan "${PLAN}" --execute
```

Use `--all --exclude-family <name>` (repeatable) instead of `--family` to plan everything that is left after some families have been migrated.

The execute and delete commands require either `--dry-run` or `--execute` and refuse to run with neither.

### Resuming after an interruption

Every command saves its progress after each batch (the plan in `<plan>.db`, the copy and delete steps in `<plan>.exec.db`). If a run stops because of a VPN drop, expired credentials or Ctrl-C, run the same command again and it continues where it stopped. A short outage is retried for up to 15 minutes before the command stops, and S3 throttling (`SlowDown`) is retried with exponential backoff; lower `--workers` if it keeps happening. Do not run two copies of the same command against one plan at the same time.

The copy and delete steps are tied to the exact plan file and the bucket they started with and refuse a plan that has changed or a different bucket. The planner's working database is tied to its bucket too. Rerunning the planner with the same database reuses its listing and HEAD results; use a new `--output` (or `--db`) to plan from the current state of the bucket.

### Safety checks

- The copy step never deletes and never overwrites: every copy is a conditional `CopyObject` (`IfNoneMatch`), so S3 itself refuses to replace an object that already exists at the destination, including with `--allow-existing-destinations`. An object that is already there is kept and verified against its source, and fails verification if it is not the copy. On a fresh start the copy step also refuses to run if a destination prefix already holds objects.
- A copy counts as verified only when its size, its ETag (where both are content hashes) or CRC64NVME checksum, its user metadata and its content type match the source, and the source still has the size and ETag recorded in the plan, whether the ETag is single-part or multipart. The destination ETag at verification is recorded.
- The delete step removes only the exact keys named in the plan, never a prefix. It requires every copy to be verified (or `--allow-partial`), and it lists the destination to confirm each verified copy is still present with the size and ETag that were verified.
- Just before a source is deleted, it is HEAD-ed again and deleted only if its size and ETag still match the plan. A key overwritten after planning is never deleted. The same check applies to `JUNK` keys. A delete names the key, not a version, so nothing may write to the source keys while the delete step runs.
- A `DROP` source is deleted only if the object that keeps its content has a verified copy and a fresh comparison of size, ETag and CRC64NVME between the two agrees. ETags are compared only where both are content hashes (single-part, not SSE-KMS or SSE-C).
- Each deleted key is written to `<plan>.deleted.csv`, with where its content is kept, before it is deleted.
- A multipart copy verified by an earlier version of the tool has no recorded destination ETag, so the delete step blocks it; rerun `pdc-execute-prefix-migration` and it is verified again.

### Restoring a deleted source

A delete on a versioned bucket adds a delete marker; the data remains as a noncurrent version until a lifecycle rule removes it. To restore a source while that version still exists, list its versions and delete the delete marker:

```bash
KEY="<deleted-source-key>"
aws s3api list-object-versions --bucket "${BUCKET}" --profile "${AWS_PROFILE_NAME}" --prefix "${KEY}"
MARKER_VERSION_ID="<version-id-of-the-delete-marker>"
aws s3api delete-object --bucket "${BUCKET}" --profile "${AWS_PROFILE_NAME}" --key "${KEY}" --version-id "${MARKER_VERSION_ID}"
```

If the bucket has a lifecycle rule that removes noncurrent versions, a deleted source cannot be restored after that rule has run. The content is still at the location recorded in `<plan>.deleted.csv`.

### Output files

| File | Contents |
|------|----------|
| `<plan>.csv` | One row per source object: `action`, `family`, `src_key`, `dst_key`, `size`, `etag`, `last_modified`, `mtime`, `reason`, `reference_key`, `version_id` |
| `<plan>_review.csv` | Objects held out of the plan; they are left untouched |
| `<plan>.db` | Planner working state (listing, metadata reads, label versions) |
| `<plan>.exec.db` | Copy, verification and delete state |
| `<plan>.deleted.csv` | Record of every deleted source key and where its content is kept |

### Limitations

- The prefixes `PDS4/` and `pds4/` are fixed in the tools.
- An object larger than 5 GiB is reported as a failed copy; multipart copies are not implemented.
- Listing is by prefix, so every object under the migrated prefixes is read once; plan one family at a time for the largest families and keep free disk space for the working state (roughly 0.7 KB per object).


## CloudFront Log Sync (`sync_cloudfront_logs.sh`)

Copies CloudFront access logs from a source S3 bucket to a destination S3 bucket, downloading them locally as a staging step. Designed for cases where the two buckets live in **different AWS accounts**, making direct server-side copy impossible — you must authenticate to each account separately.

### Prerequisites: AWS credentials for both accounts

Before running the script, ensure your `~/.aws/credentials` (or `~/.aws/config`) has named profiles for both the source and destination accounts:

```ini
# ~/.aws/credentials
[<src-profile>]
aws_access_key_id     = AKIA...
aws_secret_access_key = ...

[<dst-profile>]
aws_access_key_id     = AKIA...
aws_secret_access_key = ...
```

Or using role assumption (no long-lived keys):

```ini
# ~/.aws/config
[profile <src-profile>]
role_arn       = arn:aws:iam::<src-account-id>:role/<RoleName>
source_profile = <base-profile>
region         = us-west-2

[profile <dst-profile>]
role_arn       = arn:aws:iam::<dst-account-id>:role/<RoleName>
source_profile = <base-profile>
region         = us-west-2
```

Verify access before running:

```bash
aws s3 ls s3://<src-bucket>/ --profile <src-profile>
aws s3 ls s3://<dst-bucket>/ --profile <dst-profile>
```

### Basic usage

```bash
# Sync a specific year/month using the default buckets and profiles
scripts/sync_cloudfront_logs.sh <year> <month>

# Override buckets and profiles explicitly
scripts/sync_cloudfront_logs.sh <year> <month> \
  --src-bucket <src-bucket> --src-profile <src-profile> \
  --dst-bucket <dst-bucket> --dst-profile <dst-profile>
```

### Options

| Flag | Default | Description |
|------|---------|-------------|
| `--src-bucket <bucket>` | `pds-logs-prod` | Source S3 bucket |
| `--dst-bucket <bucket>` | `pds-logs-dev` | Destination S3 bucket |
| `--src-profile <profile>` | `prod-en-platform-engineer` | AWS profile for the source account |
| `--dst-profile <profile>` | `dev-power` | AWS profile for the destination account |
| `--prefix <prefix>` | `pdc-cds-infra/cloudfront/access/json/pds-main` | Key prefix up to the `year=` segment |
| `--scratch-dir <dir>` | `/tmp/cloudfront-sync-<year>-<month>` | Local staging directory |
| `--keep-scratch` | _(delete after upload)_ | Keep the local scratch directory when done |

The script resolves the full S3 prefix as `<prefix>/year=<year>/month=<month>/` and syncs that exact partition.

### What the script does

1. **Download** — `aws s3 sync` pulls all objects under the prefix from the source bucket into a local scratch directory, using the source profile.
2. **Upload** — `aws s3 sync` pushes those files to the same prefix in the destination bucket, using the destination profile.
3. **Verify** — lists the destination bucket and confirms every downloaded file is present; exits with code `1` and prints the missing keys if any are absent.
4. **Cleanup** — removes the scratch directory unless `--keep-scratch` was passed.

### Example

```bash
# Sync August 2026 logs, keep scratch directory for inspection
scripts/sync_cloudfront_logs.sh 2026 08 --keep-scratch
```


## Code of Conduct

All users and developers of the NASA-PDS software are expected to abide by our [Code of Conduct](https://github.com/NASA-PDS/.github/blob/main/CODE_OF_CONDUCT.md). Please read this to ensure you understand the expectations of our community.


## Development

To develop this project, use your favorite text editor, or an integrated development environment with Python support, such as [PyCharm](https://www.jetbrains.com/pycharm/).


### Contributing

For information on how to contribute to NASA-PDS codebases please take a look at our [Contributing guidelines](https://github.com/NASA-PDS/.github/blob/main/CONTRIBUTING.md).


### Installation

Install in editable mode and with extra developer dependencies into your virtual environment of choice:

    pip install --editable '.[dev]'

### Pre-commit

Configure the `pre-commit` hooks:

    pre-commit install
    pre-commit install -t pre-push
    pre-commit install -t prepare-commit-msg
    pre-commit install -t commit-msg

These hooks check for secrets, code formatting, PEP8 compliance, type hints, etc.

### Secret Detection

This repo uses [`detect-secrets`](https://github.com/Yelp/detect-secrets) via `scripts/detect_secrets_baseline.sh`. The pre-commit hook runs the check automatically on every commit.

**Per-repo exclusions** live in [`.detect-secrets-ignore`](.detect-secrets-ignore) — one regex per line, `#` for comments. Add paths or filename patterns there when a file legitimately contains placeholder/example values that trigger false positives (e.g. README credential examples).

**Workflow:**

```bash
# Re-scan after adding new files or updating .detect-secrets-ignore
scripts/detect_secrets_baseline.sh scan

# Interactively audit flagged secrets (mark each as real or false positive)
scripts/detect_secrets_baseline.sh audit

# Manual check (same as the pre-commit hook)
scripts/detect_secrets_baseline.sh
```


### Packaging

To isolate and be able to re-produce the environment for this package, you should use a [Python Virtual Environment](https://docs.python.org/3/tutorial/venv.html). To do so, run:

    python -m venv venv

Then exclusively use `venv/bin/python`, `venv/bin/pip`, etc.

If you have `tox` installed and would like it to create your environment and install dependencies for you run:

    tox --devenv <name you'd like for env> -e dev

Dependencies for development are specified as the `dev` `extras_require` in `setup.cfg`; they are installed into the virtual environment as follows:

    pip install --editable '.[dev]'

All the source code is in a sub-directory under `src`.

You should update the `setup.cfg` file with:

- name of your module
- license, default apache, update if needed
- description
- download url, when you release your package on github add the url here
- keywords
- classifiers
- install_requires, add the dependencies of you package
- extras_require, add the development Dependencies of your package
- entry_points, when your package can be called in command line, this helps to deploy command lines entry points pointing to scripts in your package

For the packaging details, see https://packaging.python.org/tutorials/packaging-projects/ as a reference.


### Configuration

It is convenient to use ConfigParser package to manage configuration. It allows a default configuration which can be overwritten by the user in a specific file in their environment. See https://pymotw.com/2/ConfigParser/

For example:

    candidates = ['my_pds_module.ini', 'my_pds_module.ini.default']
    found = parser.read(candidates)


### Logs

You should not use `print()`vin the purpose of logging information on the execution of your code. Depending on where the code runs these information could be redirected to specific log files.

To make that work, start each Python file with:

```python
"""My module."""
import logging

logger = logging.getLogger(__name__)
```

To log a message:

    logger.info("my message")

In your `main` routine, include:

    logging.basicConfig(level=logging.INFO)

to get a basic logging system configured.


### Tooling

The `dev` `extras_require` included in the template repo installs `black`, `flake8` (plus some plugins), and `mypy` along with default configuration for all of them. You can run all of these (and more!) with:

    tox -e lint


### Code Style

So that your code is readable, you should comply with the [PEP8 style guide](https://www.python.org/dev/peps/pep-0008/). Our code style is automatically enforced in via [black](https://pypi.org/project/black/) and [flake8](https://flake8.pycqa.org/en/latest/). See the [Tooling section](#-tooling) for information on invoking the linting pipeline.

❗Important note for template users❗
The included [pre-commit configuration file](.pre-commit-config.yaml) executes `flake8` (along with `mypy`) across the entire `src` folder and not only on changed files. If you're converting a pre-existing code base over to this template that may result in a lot of errors that you aren't ready to deal with.

You can instead execute `flake8` only over a diff of the current changes being made by modifying the `pre-commit` `entry` line:

    entry: git diff -u | flake8 --diff

Or you can change the `pre-commit` config so `flake8` is only called on changed files which match a certain filtering criteria:

    -   repo: local
        hooks:
        -   id: flake8
            name: flake8
            entry: flake8
            files: ^src/|tests/
            language: system


### Recommended Libraries

Python offers a large variety of libraries. In PDS scope, for the most current usage we should use:

| Library      | Usage                                           |
|--------------|------------------------------------------------ |
| configparser | manage and parse configuration files            |
| argparse     | command line argument documentation and parsing |
| requests     | interact with web APIs                          |
| lxml         | read/write XML files                            |
| json         | read/write JSON files                           |
| pyyaml       | read/write YAML files                           |
| pystache     | generate files from templates                   |

Some of these are built into Python 3; others are open source add-ons you can include in your `requirements.txt`.


### Tests

This section describes testing for your package.

A complete "build" including test execution, linting (`mypy`, `black`, `flake8`, etc.), and documentation build is executed via:

    tox


#### Unit tests

Your project should have built-in unit tests, functional, validation, acceptance, etc., tests.

For unit testing, check out the [unittest](https://docs.python.org/3/library/unittest.html) module, built into Python 3.

Tests objects should be in packages `test` modules or preferably in project 'tests' directory which mirrors the project package structure.

Our unit tests are launched with command:

    pytest

If you want your tests to run automatically as you make changes start up `pytest` in watch mode with:

    ptw


#### Integration/Behavioral Tests

One should use the `behave package` and push the test results to "testrail".

See an example in https://github.com/NASA-PDS/pds-doi-service#behavioral-testing-for-integration--testing


### Documentation

Your project should use [Sphinx](https://www.sphinx-doc.org/en/master/) to build its documentation. PDS' documentation template is already configured as part of the default build. You can build your projects docs with:

    python setup.py build_sphinx

You can access the build files in the following directory relative to the project root:

    build/sphinx/html/


## Build

    pip install wheel
    python setup.py sdist bdist_wheel


## Publication

NASA PDS packages can publish automatically using the [Roundup Action](https://github.com/NASA-PDS/roundup-action), which leverages GitHub Actions to perform automated continuous integration and continuous delivery. A default workflow that includes the Roundup is provided in the `.github/workflows/unstable-cicd.yaml` file. (Unstable here means an interim release.)


### Manual Publication

Create the package:

    python setup.py bdist_wheel

Publish it as a Github release.

Publish on PyPI (you need a PyPI account and configure `$HOME/.pypirc`):

    pip install twine
    twine upload dist/*

Or publish on the Test PyPI (you need a Test PyPI account and configure `$HOME/.pypirc`):

    pip install twine
    twine upload --repository testpypi dist/*

## CI/CD

The template repository comes with our two "standard" CI/CD workflows, `stable-cicd` and `unstable-cicd`. The unstable build runs on any push to `main` (± ignoring changes to specific files) and the stable build runs on push of a release branch of the form `release/<release version>`. Both of these make use of our GitHub actions build step, [Roundup](https://github.com/NASA-PDS/roundup-action). The `unstable-cicd` will generate (and constantly update) a SNAPSHOT release. If you haven't done a formal software release you will end up with a `v0.0.0-SNAPSHOT` release (see NASA-PDS/roundup-action#56 for specifics).
