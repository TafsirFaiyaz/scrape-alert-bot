"""Pure utility helpers: URL canonicalization, price parsing, and hashing."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "ref",
    "ref_",
    "referrer",
    "_ga",
    "_gl",
}
TRACKING_PREFIXES = ("utm_", "pk_", "mtm_")

_NUMBER_RE = re.compile(r"\d[\d\s.,'\u2019]*\d|\d")


def canonicalize_url(raw_url: str, base: str | None = None) -> str:
    """Return a stable canonical URL.

    * resolves relative URLs against ``base``
    * lowercases scheme/host and removes default ports
    * drops fragments and common tracking parameters
    * sorts query parameters and collapses duplicate slashes
    """
    absolute = urljoin(base or "", raw_url.strip())
    parts = urlsplit(absolute)

    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host

    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")

    query_pairs = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered in TRACKING_PARAMS or lowered.startswith(TRACKING_PREFIXES):
            continue
        query_pairs.append((key, value))
    query_pairs.sort(key=lambda pair: (pair[0].lower(), pair[1]))

    return urlunsplit((scheme, netloc, path, urlencode(query_pairs, doseq=True), ""))


def normalize_title(title: str) -> str:
    """Unicode-normalize, collapse whitespace, and casefold a title."""
    normalized = unicodedata.normalize("NFKC", title)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized.casefold()


def compute_item_hash(canonical_url: str, normalized_title: str) -> str:
    """Deterministic SHA-256 over canonical URL + normalized title."""
    payload = f"{canonical_url}\x1f{normalized_title}".encode()
    return hashlib.sha256(payload).hexdigest()


def slugify(value: str, *, max_length: int = 60) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    return (value or "item")[:max_length].strip("-")


def utc_now() -> datetime:
    return datetime.now(tz=UTC)


def utc_now_iso() -> str:
    return utc_now().isoformat(timespec="seconds")


def parse_price(text: str | None) -> float | None:
    """Parse a human-formatted price into a float.

    Handles ``$19.99``, ``£1,234.50``, ``1.234,56 €``, ``1 234,56`` and
    price ranges such as ``"Now $12.50"`` by taking the first numeric token.
    """
    if not text:
        return None

    cleaned = unicodedata.normalize("NFKC", text).replace("\u00a0", " ")
    for token in _NUMBER_RE.findall(cleaned):
        value = _parse_numeric_token(token)
        if value is not None:
            return round(value, 2)
    return None


def _parse_numeric_token(token: str) -> float | None:
    value = re.sub(r"[\s'\u2019]", "", token).strip(".,")
    if not value or not re.fullmatch(r"\d[\d.,]*", value):
        return None

    if "," in value and "." in value:
        decimal_sep = "," if value.rfind(",") > value.rfind(".") else "."
        thousands_sep = "." if decimal_sep == "," else ","
        value = value.replace(thousands_sep, "")
        if value.count(decimal_sep) > 1:
            head, tail = value.rsplit(decimal_sep, 1)
            value = head.replace(decimal_sep, "") + "." + tail
        else:
            value = value.replace(decimal_sep, ".")
    elif "," in value:
        parts = value.split(",")
        if len(parts) == 2 and 1 <= len(parts[1]) <= 2:
            value = f"{parts[0]}.{parts[1]}"
        else:
            value = "".join(parts)
    elif "." in value:
        parts = value.split(".")
        if len(parts) == 2 and len(parts[1]) == 3 and 1 <= len(parts[0]) <= 3:
            # "1.234" in price context is a thousands separator.
            value = "".join(parts)
        elif len(parts) > 2:
            if len(parts[-1]) in (1, 2):
                value = "".join(parts[:-1]) + "." + parts[-1]
            else:
                value = "".join(parts)

    try:
        parsed = float(value)
    except ValueError:
        return None
    if parsed < 0:
        return None
    return parsed


def price_drop_percent(previous: float | None, current: float | None) -> float | None:
    if previous is None or current is None or previous <= 0 or current >= previous:
        return None
    return round((previous - current) / previous * 100, 2)


def format_money(amount: float | None, currency: str = "USD") -> str:
    if amount is None:
        return "price unavailable"
    symbols = {"USD": "$", "GBP": "£", "EUR": "€", "BDT": "৳", "INR": "₹"}
    symbol = symbols.get(currency.upper())
    formatted = f"{amount:,.2f}"
    return f"{symbol}{formatted}" if symbol else f"{formatted} {currency.upper()}"
