"""Alert eligibility rules (keyword and price thresholds)."""

from __future__ import annotations

from dataclasses import dataclass

from models import AlertPolicy, AlertReason, FilterConfig, NormalizedItem, TargetConfig
from utils import price_drop_percent


@dataclass(frozen=True)
class Eligibility:
    eligible: bool
    reason: str | None = None
    drop_percent: float | None = None

    def __bool__(self) -> bool:
        return self.eligible


def evaluate_eligibility(
    item: NormalizedItem,
    target: TargetConfig,
    reason: AlertReason | None,
    previous_price: float | None,
) -> Eligibility:
    """Decide whether an alert obligation should be delivered.

    Deduplication happens in storage; this layer only applies user policy:
    keyword filters, the price band, and the minimum drop percentage.
    """
    if reason is None:
        return Eligibility(False, "not-an-alert-candidate")
    if not target.alert.enabled:
        return Eligibility(False, "alerts-disabled")

    keyword = _keyword_verdict(item, target.filters)
    if keyword:
        return Eligibility(False, keyword)

    price = _price_verdict(item, target.filters)
    if price:
        return Eligibility(False, price)

    drop = price_drop_percent(previous_price, item.price)
    if reason is AlertReason.PRICE_DROP:
        policy = target.alert
        if not policy.on_price_drop:
            return Eligibility(False, "price-drop-alerts-disabled")
        if drop is not None and drop < policy.min_drop_percent:
            return Eligibility(
                False, f"drop-below-threshold ({drop}% < {policy.min_drop_percent}%)"
            )

    return Eligibility(True, None, drop)


def _keyword_verdict(item: NormalizedItem, filters: FilterConfig) -> str | None:
    haystack = item.normalized_title
    includes = [keyword.casefold() for keyword in filters.include_keywords if keyword]
    excludes = [keyword.casefold() for keyword in filters.exclude_keywords if keyword]

    if includes and not any(keyword in haystack for keyword in includes):
        return "keyword-not-included"
    for keyword in excludes:
        if keyword in haystack:
            return f"keyword-excluded ({keyword})"
    return None


def _price_verdict(item: NormalizedItem, filters: FilterConfig) -> str | None:
    needs_price = filters.min_price is not None or filters.max_price is not None
    if needs_price and item.price is None:
        return "price-required-but-missing"
    if item.price is None:
        return None
    if filters.min_price is not None and item.price < filters.min_price:
        return f"below-min-price ({item.price} < {filters.min_price})"
    if filters.max_price is not None and item.price > filters.max_price:
        return f"above-max-price ({item.price} > {filters.max_price})"
    return None


def describe_policy(policy: AlertPolicy) -> str:
    parts = []
    if not policy.enabled:
        parts.append("disabled")
    else:
        parts.append("enabled")
        if policy.on_price_drop:
            parts.append(f"drops >= {policy.min_drop_percent:g}%")
        else:
            parts.append("new items only")
    return ", ".join(parts)
