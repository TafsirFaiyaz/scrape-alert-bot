"""Shared test helpers (not test cases)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from models import AppConfig, NormalizedItem, NotificationSettings, TargetConfig

PRIMARY_FIELDS: dict[str, Any] = {
    "title": {
        "primary": {"css": "h3 a", "attribute": "title"},
        "fallbacks": [{"css": "h3"}, {"xpath": ".//h3/a", "attribute": "title"}],
    },
    "price": {
        "primary": {"css": ".price_color"},
        "fallbacks": [
            {"css": ".product_price .price_color"},
            {"xpath": ".//*[contains(@class, 'price_color')]"},
        ],
    },
    "url": {
        "primary": {"css": "h3 a", "attribute": "href"},
        "fallbacks": [{"css": "a", "attribute": "href"}],
    },
}

FALLBACK_FIELDS: dict[str, Any] = {
    "title": {
        "primary": {"css": "h2.title"},
        "fallbacks": [{"css": "h2.name", "regex": r"(.+)"}],
    },
    "price": {
        "primary": {"css": ".price"},
        "fallbacks": [{"css": "span.cost", "attribute": "data-price"}],
    },
    "url": {
        "primary": {"css": "a.product-link", "attribute": "href"},
        "fallbacks": [{"css": "a.link", "attribute": "href"}],
    },
}


def make_target(
    url: str,
    *,
    name: str = "fixture-target",
    fields: dict[str, Any] | None = None,
    item_selector: dict[str, Any] | None = None,
    item_fallbacks: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> TargetConfig:
    data: dict[str, Any] = {
        "name": name,
        "url": url,
        "enabled": True,
        "interval_minutes": 30,
        "max_items": 100,
        "item_selector": item_selector or {"css": "article.product_pod"},
        "item_fallbacks": item_fallbacks or [],
        "fields": fields or PRIMARY_FIELDS,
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
            "currency": "GBP",
        },
    }
    data.update(overrides)
    return TargetConfig.model_validate(data)


def make_app_config(
    tmp_path: Path,
    targets: list[TargetConfig] | None = None,
    **overrides: Any,
) -> AppConfig:
    data: dict[str, Any] = {
        "name": "test-bot",
        "database_path": str(tmp_path / "test.db"),
        "log_dir": str(tmp_path / "logs"),
        "error_screenshot_dir": str(tmp_path / "logs" / "errors"),
        "timezone": "UTC",
        "headless": True,
        "jitter_min_seconds": 0.0,
        "jitter_max_seconds": 0.0,
        "max_retries": 0,
        "backoff_base_seconds": 0.01,
        "backoff_max_seconds": 0.1,
        "navigation_timeout_ms": 15000,
        "action_timeout_ms": 5000,
        "health_alert_cooldown_minutes": 60,
        "run_on_start": False,
        "targets": targets or [make_target("https://example.com")],
    }
    data.update(overrides)
    return AppConfig.model_validate(data)


def make_item(
    *,
    title: str = "Test Product",
    price: float | None = 100.0,
    url: str = "https://shop.example.com/p/1",
    target: str = "fixture-target",
    currency: str = "USD",
) -> NormalizedItem:
    return NormalizedItem.build(
        target_name=target,
        title=title,
        price=price,
        url=url,
        currency=currency,
    )


def make_notifications(**overrides: Any) -> NotificationSettings:
    return NotificationSettings.model_validate(overrides)
