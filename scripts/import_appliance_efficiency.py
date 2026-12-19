"""Load energy-label data for the appliance efficiency card (#22).

Run it from the repository root, with the Firebase variables set in .env:

    python scripts/import_appliance_efficiency.py --dry-run
    python scripts/import_appliance_efficiency.py
    python scripts/import_appliance_efficiency.py --file ~/eprel-export.csv

Running it twice never duplicates a label. With --dry-run nothing is written
and the report shows what would change. The exit code is 1 when a row is
rejected, 0 otherwise.
"""

from __future__ import annotations

import argparse
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))

import catalogue_import  # noqa: E402
import config  # noqa: E402,F401  (loads .env)
import efficiency_import  # noqa: E402

DEFAULT_FILE = ROOT / "scripts" / "seed" / "appliance_efficiency.csv"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import appliance energy labels into Firestore.")
    parser.add_argument("--file", type=pathlib.Path, default=DEFAULT_FILE, help="CSV or JSON to import")
    parser.add_argument("--dry-run", action="store_true", help="report without writing anything")
    args = parser.parse_args(argv)

    try:
        store = catalogue_import.FirestoreCatalogue()
        report = efficiency_import.import_file(store, args.file, dry_run=args.dry_run)
    except catalogue_import.FeedError as exc:
        print(f"FAILED - {exc}")
        return 1

    print(report.summary())
    for line in report.details():
        print(line)
    if args.dry_run:
        print("(dry run: nothing was written)")
    return 1 if report.rejected else 0


if __name__ == "__main__":
    raise SystemExit(main())
