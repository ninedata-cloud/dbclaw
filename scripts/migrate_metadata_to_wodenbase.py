"""Offline PostgreSQL → Wodenbase migration. See docs/WODENBASE_MIGRATION.md."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.migrations.copy_to_wodenbase import MetadataCopyError, copy_metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Read-only preflight; no target tables created")
    mode.add_argument("--copy", action="store_true", help="Copy and verify; stop all application writers first")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--report", type=Path, help="Write counts and SHA-256 digests (no row values or URLs)")
    args = parser.parse_args()
    source = os.environ.get("DBCLAW_MIGRATION_SOURCE_URL")
    target = os.environ.get("DBCLAW_MIGRATION_TARGET_URL")
    if not source or not target:
        parser.error("Set DBCLAW_MIGRATION_SOURCE_URL and DBCLAW_MIGRATION_TARGET_URL")
    report_file = None
    try:
        # Reserve the report before any database writes. Never overwrite an
        # existing report, and keep metadata digests private to the operator.
        if args.report:
            report_file = os.fdopen(os.open(args.report, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8")
        report = asyncio.run(copy_metadata(
            source, target, copy=args.copy, batch_size=args.batch_size,
            progress=lambda table, rows: print(f"Verified {table}: {rows} rows", file=sys.stderr, flush=True),
        ))
    except (MetadataCopyError, OSError) as exc:
        message = str(exc) if isinstance(exc, MetadataCopyError) else f"Report file error: {type(exc).__name__}"
        report = {"status": "failed", "error": message}
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if report_file:
        with report_file:
            report_file.write(encoded)
    print(encoded, end="")
    return 1 if report["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
