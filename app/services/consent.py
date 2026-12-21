from datetime import UTC, datetime

from app.models import Customer


def set_consent(customer: Customer, value: bool) -> None:
    """consent_at records the last real decision: a grant or a withdrawal."""
    if customer.consent is not value:
        # None means a new row: "no" there is the default, not a withdrawal.
        if value or customer.consent is not None:
            customer.consent_at = datetime.now(UTC)
        customer.consent = value
