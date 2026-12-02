from __future__ import annotations

import pytest

from tests.support import make_item
from utils import (
    canonicalize_url,
    compute_item_hash,
    format_money,
    normalize_title,
    parse_price,
    price_drop_percent,
    slugify,
)


def test_canonicalize_url_lowercases_and_strips_tracking() -> None:
    result = canonicalize_url(
        "HTTPS://Example.COM:443/a//b/?utm_source=news&b=2&a=1&fbclid=xyz#section"
    )
    assert result == "https://example.com/a/b?a=1&b=2"


def test_canonicalize_url_resolves_relative_and_root_slash() -> None:
    assert canonicalize_url("/product/1/", base="https://shop.test/list") == (
        "https://shop.test/product/1"
    )
    assert canonicalize_url("https://shop.test") == "https://shop.test/"


def test_canonicalize_keeps_meaningful_query_params() -> None:
    result = canonicalize_url("https://shop.test/p?id=42&utm_campaign=x")
    assert result == "https://shop.test/p?id=42"


def test_normalize_title_collapses_unicode_and_case() -> None:
    assert normalize_title("  \uff21  Light\tin the   Attic ") == "a light in the attic"


def test_hash_is_deterministic_and_tracking_insensitive() -> None:
    first = make_item(title="A Light", url="https://shop.test/p/1?utm_source=x")
    second = make_item(title="  a   LIGHT ", url="https://shop.test/p/1")
    assert first.item_hash == second.item_hash
    assert first.item_hash == compute_item_hash("https://shop.test/p/1", "a light")
    assert len(first.item_hash) == 64


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("£51.77", 51.77),
        ("$19.99", 19.99),
        ("Now $12.50", 12.50),
        ("£1,234.50", 1234.50),
        ("1.234,56 €", 1234.56),
        ("1 234,56", 1234.56),
        ("1,23", 1.23),
        ("1.234", 1234.0),
        ("12,345,678.90", 12345678.90),
        ("Free", None),
        ("Call for price", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_price(raw: str | None, expected: float | None) -> None:
    assert parse_price(raw) == expected


def test_format_money_and_drop_percent() -> None:
    assert format_money(1234.5, "USD") == "$1,234.50"
    assert format_money(10, "GBP") == "£10.00"
    assert format_money(None, "GBP") == "price unavailable"
    assert price_drop_percent(100, 80) == 20.0
    assert price_drop_percent(100, 120) is None
    assert price_drop_percent(None, 80) is None


def test_slugify() -> None:
    assert slugify("Books to Scrape!") == "books-to-scrape"
    assert slugify("***") == "item"
