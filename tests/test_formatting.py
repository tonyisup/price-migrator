import pytest

from pricemigrate.core.formatting import billing_label, format_amount, format_price


@pytest.mark.parametrize("amount,currency,expected", [
    (1000, "usd", "$10.00"),
    (123456, "usd", "$1,234.56"),
    (999, "eur", "€9.99"),
    (1000, "jpy", "¥1,000"),
    (15000, "krw", "₩15,000"),
    (1000, "JPY", "¥1,000"),
    (0, "usd", "$0.00"),
    (None, "usd", "tiered pricing"),
    (1050, "chf", "10.50 CHF"),
    (12345, "kwd", "12.345 KWD"),
    (50000, "isk", "500 ISK"),
])
def test_format_amount(amount, currency, expected):
    assert format_amount(amount, currency) == expected


def test_format_price_and_billing():
    assert format_price({"unit_amount": 1000, "currency": "usd", "interval": "month", "interval_count": 1}) \
        == "$10.00 / month"
    assert format_price({"unit_amount": 3000, "currency": "eur", "interval": "month", "interval_count": 3}) \
        == "€30.00 / 3 months"
    assert billing_label("year", 1) == "yearly" and billing_label("week", 2) == "every 2 weeks"
