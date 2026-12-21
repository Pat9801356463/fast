"""CSV import: one row per policy. Bad rows are rejected and reported; good rows load.

Re-running the same file changes nothing. An import can never clear do_not_call,
and cannot re-grant consent that was withdrawn.
"""

import csv
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from pydantic import Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models import Customer, Policy, Vehicle
from app.schemas import In, Phone, PolicyFields, PolicyStatus, PolicyType, Registration
from app.services.consent import set_consent

REQUIRED = {"name", "phone", "registration_number", "insurer", "policy_number", "policy_type", "expiry_date"}
OPTIONAL = {"preferred_language", "consent", "do_not_call", "make", "model", "year", "premium", "start_date", "status"}
_TRUE, _FALSE = {"yes", "y", "true", "1"}, {"no", "n", "false", "0"}


class Row(In):
    name: str = Field(min_length=1, max_length=200)
    phone: Phone
    preferred_language: str | None = Field(None, max_length=16)
    consent: bool | None = None
    do_not_call: bool | None = None
    registration_number: Registration
    make: str | None = Field(None, max_length=64)
    model: str | None = Field(None, max_length=64)
    year: int | None = Field(None, ge=1950, le=2100)
    insurer: str = Field(min_length=1, max_length=100)
    policy_number: str = Field(min_length=1, max_length=64)
    policy_type: PolicyType
    premium: Decimal | None = None
    start_date: date | None = None
    expiry_date: date
    status: PolicyStatus | None = None

    @field_validator("consent", "do_not_call", mode="before")
    @classmethod
    def _flag(cls, v):
        if v is None:
            return None
        low = str(v).strip().lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise ValueError("use yes or no")

    @field_validator("expiry_date", "start_date", mode="before")
    @classmethod
    def _iso_only(cls, v):
        if isinstance(v, str) and not (len(v) == 10 and v[4] == v[7] == "-"):
            raise ValueError("use YYYY-MM-DD")
        return v


@dataclass
class Report:
    imported: int = 0
    rejected: list[tuple[int, str]] = field(default_factory=list)
    warnings: list[tuple[int, str]] = field(default_factory=list)


class Rejected(Exception):
    pass


def _same_name(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _apply(session: Session, row: Row, line: int, report: Report, synthetic: bool) -> None:
    customer = session.scalar(select(Customer).where(Customer.phone == row.phone))
    if customer is None:
        customer = Customer(name=row.name, phone=row.phone, do_not_call=False, is_synthetic=synthetic)
        set_consent(customer, bool(row.consent))
        session.add(customer)
    else:
        if not _same_name(customer.name, row.name):
            raise Rejected("phone already belongs to a customer with a different name")
        if row.consent is False:
            set_consent(customer, False)
        elif row.consent and not customer.consent:
            if customer.consent_at is None:
                set_consent(customer, True)
            else:
                report.warnings.append((line, "consent was withdrawn earlier; not re-granted"))
    if row.do_not_call:
        customer.do_not_call = True
    if row.preferred_language:
        customer.preferred_language = row.preferred_language
    session.flush()

    vehicle = session.scalar(select(Vehicle).where(Vehicle.registration_number == row.registration_number))
    if vehicle is None:
        vehicle = Vehicle(customer_id=customer.id, registration_number=row.registration_number)
        session.add(vehicle)
    elif vehicle.customer_id != customer.id:
        raise Rejected("vehicle is registered to another customer")
    for name in ("make", "model", "year"):
        if getattr(row, name) is not None:
            setattr(vehicle, name, getattr(row, name))
    session.flush()

    policy = session.scalar(
        select(Policy).where(Policy.insurer == row.insurer, Policy.policy_number == row.policy_number)
    )
    if policy is not None and policy.vehicle_id != vehicle.id:
        raise Rejected("policy number already used for another vehicle")

    values = {
        name: getattr(row, name)
        for name in ("policy_type", "premium", "start_date", "expiry_date", "status")
        if getattr(row, name) is not None
    }
    # Validate the result of the merge with the same rules the API uses.
    merged = {
        name: getattr(policy, name)
        for name in ("policy_type", "premium", "start_date", "expiry_date", "status")
        if policy is not None
    } | values
    PolicyFields(insurer=row.insurer, policy_number=row.policy_number, **merged)

    if policy is None:
        session.add(Policy(vehicle_id=vehicle.id, insurer=row.insurer, policy_number=row.policy_number, **values))
    else:
        for name, value in values.items():
            setattr(policy, name, value)
    session.flush()


def _reason(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'row'}: {e['msg']}" for e in exc.errors())
    if isinstance(exc, DBAPIError):
        return "database rejected the row"
    return str(exc)


def import_csv(session: Session, lines: Iterable[str], *, synthetic: bool = False) -> Report:
    """Load rows into the session. The caller commits (or rolls back for a dry run)."""
    reader = csv.DictReader(lines)
    headers = set(reader.fieldnames or [])
    if missing := REQUIRED - headers:
        raise ValueError(f"missing columns: {', '.join(sorted(missing))}")
    if unknown := headers - REQUIRED - OPTIONAL:
        raise ValueError(f"unknown columns: {', '.join(sorted(map(str, unknown)))}")

    session.info.setdefault("actor", "csv-import")
    report = Report()
    for record in reader:
        line = reader.line_num
        try:
            if None in record:
                raise Rejected("too many fields")
            row = Row(**{k: v.strip() for k, v in record.items() if v and v.strip()})
            with session.begin_nested():
                _apply(session, row, line, report, synthetic)
            report.imported += 1
        except (ValidationError, Rejected, DBAPIError) as exc:
            report.rejected.append((line, _reason(exc)))
            report.warnings = [w for w in report.warnings if w[0] != line]
    return report
