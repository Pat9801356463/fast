"""Usage: python -m scripts.import_csv FILE [--dry-run]"""

import argparse
import sys

from app.db import SessionLocal
from app.services.importer import import_csv


def main() -> int:
    parser = argparse.ArgumentParser(description="Import customers and policies from CSV")
    parser.add_argument("file")
    parser.add_argument("--dry-run", action="store_true", help="validate only, save nothing")
    args = parser.parse_args()

    with open(args.file, newline="", encoding="utf-8-sig") as handle, SessionLocal() as session:
        try:
            report = import_csv(session, handle)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.dry_run:
            session.rollback()
        else:
            session.commit()

    print(f"{'valid' if args.dry_run else 'imported'}: {report.imported}, rejected: {len(report.rejected)}")
    for line, message in report.warnings:
        print(f"  line {line} warning: {message}")
    for line, message in report.rejected:
        print(f"  line {line} rejected: {message}")
    return 1 if report.rejected else 0


if __name__ == "__main__":
    sys.exit(main())
