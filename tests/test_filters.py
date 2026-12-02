from __future__ import annotations

from filters import evaluate_eligibility
from models import AlertReason
from tests.support import make_item, make_target


def target(**overrides: object):
    data = {
        "filters": {
            "include_keywords": [],
            "exclude_keywords": [],
            "min_price": None,
            "max_price": None,
        },
        "alert": {
            "enabled": True,
            "on_price_drop": True,
            "min_drop_percent": 0.0,
            "currency": "USD",
        },
    }
    data.update(overrides)
    return make_target("https://shop.test", **data)


def test_new_item_within_policy_is_eligible() -> None:
    result = evaluate_eligibility(make_item(price=50), target(), AlertReason.NEW, None)
    assert result.eligible
    assert result.drop_percent is None


def test_no_reason_is_never_eligible() -> None:
    assert not evaluate_eligibility(make_item(), target(), None, None)


def test_keyword_include_and_exclude() -> None:
    policy = target(filters={"include_keywords": ["keyboard"], "exclude_keywords": ["used"]})
    item = make_item(title="Mechanical Keyboard", price=50)
    assert evaluate_eligibility(item, policy, AlertReason.NEW, None).eligible

    excluded = make_item(title="Used Mechanical Keyboard", price=50)
    verdict = evaluate_eligibility(excluded, policy, AlertReason.NEW, None)
    assert not verdict.eligible
    assert "keyword-excluded" in (verdict.reason or "")


def test_keyword_include_miss() -> None:
    policy = target(filters={"include_keywords": ["monitor"]})
    verdict = evaluate_eligibility(
        make_item(title="Keyboard", price=50), policy, AlertReason.NEW, None
    )
    assert verdict.reason == "keyword-not-included"


def test_price_band() -> None:
    policy = target(filters={"min_price": 10, "max_price": 100})
    assert evaluate_eligibility(make_item(price=10), policy, AlertReason.NEW, None).eligible
    assert not evaluate_eligibility(make_item(price=9.99), policy, AlertReason.NEW, None).eligible
    assert not evaluate_eligibility(make_item(price=100.01), policy, AlertReason.NEW, None).eligible


def test_price_required_when_threshold_set() -> None:
    policy = target(filters={"max_price": 100})
    verdict = evaluate_eligibility(make_item(price=None), policy, AlertReason.NEW, None)
    assert verdict.reason == "price-required-but-missing"


def test_min_drop_percent() -> None:
    policy = target(alert={"on_price_drop": True, "min_drop_percent": 10})
    verdict = evaluate_eligibility(make_item(price=95), policy, AlertReason.PRICE_DROP, 100)
    assert not verdict.eligible
    assert "drop-below-threshold" in (verdict.reason or "")

    verdict = evaluate_eligibility(make_item(price=89), policy, AlertReason.PRICE_DROP, 100)
    assert verdict.eligible
    assert verdict.drop_percent == 11.0


def test_price_drop_alerts_can_be_disabled() -> None:
    policy = target(alert={"on_price_drop": False})
    verdict = evaluate_eligibility(make_item(price=80), policy, AlertReason.PRICE_DROP, 100)
    assert verdict.reason == "price-drop-alerts-disabled"


def test_alerts_can_be_disabled_globally() -> None:
    policy = target(alert={"enabled": False})
    assert not evaluate_eligibility(make_item(price=50), policy, AlertReason.NEW, None).eligible
