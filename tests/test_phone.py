import pytest

from app.phone import normalize_phone


@pytest.mark.parametrize(
    "raw",
    ["+91 98765 43210", "919876543210", "09876543210", "9876543210", "+91-98765-43210", "91 9876543210"],
)
def test_indian_shapes(raw):
    assert normalize_phone(raw) == "+919876543210"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "12345",
        "1234567890",
        "98765432100",
        "9876543210.0",
        "9.87654E+11",
        "+91987654321",
        "abc",
        "９８７６５４３２１０",
    ],
)
def test_rejects(raw):
    assert normalize_phone(raw) is None
