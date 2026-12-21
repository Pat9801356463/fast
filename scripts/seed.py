"""Seed synthetic customers through the CSV importer.

Usage: python -m scripts.seed [--count 300] [--as-of YYYY-MM-DD]

Phone numbers are made up but may belong to real people. Every seeded customer
is flagged is_synthetic; the telephony layer must never dial one.
"""

import argparse
import csv
import io
import random
from datetime import date, timedelta

from app.clock import today_ist
from app.db import SessionLocal
from app.services.importer import OPTIONAL, REQUIRED, import_csv

FIRST = ["Aarav", "Priya", "Rohit", "Sneha", "Vikram", "Anjali", "Imran", "Kavita", "Suresh", "Neha"]
LAST = ["Kumar", "Sharma", "Singh", "Gupta", "Verma", "Khan", "Iyer", "Das", "Yadav", "Jha"]
CARS = [("Maruti", "Swift"), ("Hyundai", "i20"), ("Tata", "Nexon"), ("Honda", "City"), ("Mahindra", "XUV300")]
INSURERS = ["Demo General", "Sample Assurance", "Test Insurance Co"]


def rows(count: int, as_of: date, seed: int = 42) -> list[dict]:
    """Deterministic. Edge cases repeat every 20 customers (index modulo 20)."""
    rng = random.Random(seed)
    out: list[dict] = []
    for i in range(count):
        case = i % 20
        expiry = as_of + timedelta(days=rng.choice([1, 7, 15, 30, 45, 90, 200]))
        if case < 5:  # guarantee some rows in every campaign stage
            expiry = as_of + timedelta(days=[1, 7, 15, 30, 30][case])
        make, model = rng.choice(CARS)
        base = {
            "name": f"{rng.choice(FIRST)} {rng.choice(LAST)}",
            "phone": f"+9160000{i:05d}",
            "preferred_language": "hinglish",
            "consent": "no" if case == 6 else "yes",
            "do_not_call": "yes" if case == 5 else "no",
            "registration_number": f"BR01ZZ{i:04d}",
            "make": make,
            "model": model,
            "year": rng.randint(2014, 2025),
            "insurer": rng.choice(INSURERS),
            "policy_number": f"SYN-{i:05d}-A",
            "policy_type": rng.choice(["comprehensive", "third_party"]),
            "premium": rng.randrange(3000, 30000, 100),
            "start_date": expiry - timedelta(days=364),
            "expiry_date": expiry,
            "status": "active",
        }
        out.append(base)
        if case == 7:  # already renewed, old row marked
            out[-1] = base | {"status": "renewed"}
        elif case == 8:  # already renewed, old row never marked
            out.append(
                base
                | {
                    "policy_number": f"SYN-{i:05d}-B",
                    "start_date": expiry + timedelta(days=1),
                    "expiry_date": expiry + timedelta(days=365),
                }
            )
        elif case == 9:  # one customer, two vehicles
            out.append(base | {"registration_number": f"BR01ZY{i:04d}", "policy_number": f"SYN-{i:05d}-B"})
        elif case == 10:  # one vehicle, separate third-party and own-damage policies
            out[-1] = base | {"policy_type": "third_party"}
            out.append(
                base
                | {
                    "policy_number": f"SYN-{i:05d}-B",
                    "policy_type": "own_damage",
                    "expiry_date": expiry + timedelta(days=60),
                }
            )
    return out


def to_csv(records: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=sorted(REQUIRED | OPTIONAL))
    writer.writeheader()
    writer.writerows(records)
    return buffer.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=300, choices=range(1, 501), metavar="1-500")
    parser.add_argument("--as-of", type=date.fromisoformat, default=None)
    args = parser.parse_args()

    with SessionLocal() as session:
        session.info["actor"] = "seed"
        report = import_csv(session, io.StringIO(to_csv(rows(args.count, args.as_of or today_ist()))), synthetic=True)
        session.commit()
    print(f"seeded rows: {report.imported}, rejected: {len(report.rejected)}")


if __name__ == "__main__":
    main()
