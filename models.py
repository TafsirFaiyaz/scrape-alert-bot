"""Pydantic models for configuration and normalized scrape results.

The configuration layer is deliberately strict: unknown keys and malformed
selectors fail at startup instead of producing an empty, silently broken run.
"""

from __future__ import annotations

import math
import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from utils import (
    canonicalize_url,
    compute_item_hash,
    normalize_title,
    slugify,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---------------------------------------------------------------------------
# Selectors
# ---------------------------------------------------------------------------


class SelectorSpec(StrictModel):
    """A single CSS or XPath selector with optional attribute and regex."""

    css: str | None = Field(default=None, description="CSS selector, e.g. 'h2.title'")
    xpath: str | None = Field(default=None, description="XPath, e.g. './/h2'")
    attribute: str | None = Field(
        default=None,
        description="Read this attribute instead of inner text (e.g. 'href').",
    )
    regex: str | None = Field(
        default=None,
        description="Optional regex applied to the raw value; first group wins.",
    )

    @model_validator(mode="after")
    def _exactly_one_locator(self) -> SelectorSpec:
        provided = [name for name in ("css", "xpath") if getattr(self, name)]
        if len(provided) != 1:
            raise ValueError("selector must define exactly one of 'css' or 'xpath'")
        return self

    @property
    def playwright_selector(self) -> str:
        """Return a selector string accepted by Playwright locators."""
        if self.css:
            return self.css
        assert self.xpath is not None
        return self.xpath if self.xpath.startswith("xpath=") else f"xpath={self.xpath}"


class FieldSelector(StrictModel):
    """Primary selector plus an ordered fallback chain for one field."""

    primary: SelectorSpec
    fallbacks: list[SelectorSpec] = Field(default_factory=list)

    @property
    def chain(self) -> list[SelectorSpec]:
        return [self.primary, *self.fallbacks]


class FieldsConfig(StrictModel):
    title: FieldSelector
    price: FieldSelector | None = None
    url: FieldSelector | None = None


# ---------------------------------------------------------------------------
# Alert policy and filters
# ---------------------------------------------------------------------------


class FilterConfig(StrictModel):
    include_keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    min_price: float | None = None
    max_price: float | None = None

    @model_validator(mode="after")
    def _price_band(self) -> FilterConfig:
        for value in (self.min_price, self.max_price):
            if value is not None and (not math.isfinite(value) or value < 0):
                raise ValueError("price thresholds must be finite and non-negative")
        if (
            self.min_price is not None
            and self.max_price is not None
            and self.min_price > self.max_price
        ):
            raise ValueError("filters.min_price cannot exceed filters.max_price")
        return self


class AlertPolicy(StrictModel):
    enabled: bool = True
    on_price_drop: bool = True
    min_drop_percent: float = Field(default=0.0, ge=0.0, le=100.0)
    currency: str = Field(default="USD", min_length=3, max_length=3)

    @field_validator("currency")
    @classmethod
    def _uppercase_currency(cls, value: str) -> str:
        return value.upper()


class TargetConfig(StrictModel):
    name: str
    url: str
    enabled: bool = True
    interval_minutes: int = Field(default=30, ge=1, le=10080)
    max_items: int = Field(default=100, ge=1, le=1000)
    item_selector: SelectorSpec
    item_fallbacks: list[SelectorSpec] = Field(default_factory=list)
    wait_for: SelectorSpec | None = Field(
        default=None,
        description="Optional selector to wait for after navigation (JS-rendered grids).",
    )
    fields: FieldsConfig
    filters: FilterConfig = Field(default_factory=FilterConfig)
    alert: AlertPolicy = Field(default_factory=AlertPolicy)

    @field_validator("name")
    @classmethod
    def _safe_name(cls, value: str) -> str:
        if not value or slugify(value) != value:
            raise ValueError("name must be a lowercase slug (letters, digits, hyphens)")
        return value

    @field_validator("url")
    @classmethod
    def _supported_scheme(cls, value: str) -> str:
        if not re.match(r"^(https?|file)://", value, flags=re.IGNORECASE):
            raise ValueError("url must start with http://, https://, or file://")
        return value

    @property
    def item_selector_chain(self) -> list[SelectorSpec]:
        return [self.item_selector, *self.item_fallbacks]


# ---------------------------------------------------------------------------
# Application configuration
# ---------------------------------------------------------------------------


class AppConfig(StrictModel):
    name: str = "scrape-alert-bot"
    database_path: str = "./data/scraper.db"
    log_dir: str = "./logs"
    error_screenshot_dir: str = "./logs/errors"
    timezone: str = "UTC"

    browser: Literal["chromium", "firefox", "webkit"] = "chromium"
    headless: bool = True
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    viewport_width: int = Field(default=1366, ge=320, le=7680)
    viewport_height: int = Field(default=900, ge=240, le=4320)
    navigation_timeout_ms: int = Field(default=45000, ge=1000)
    action_timeout_ms: int = Field(default=15000, ge=500)

    jitter_min_seconds: float = Field(default=2.0, ge=0.0, le=120.0)
    jitter_max_seconds: float = Field(default=6.0, ge=0.0, le=120.0)

    max_retries: int = Field(default=3, ge=0, le=10)
    backoff_base_seconds: float = Field(default=2.0, ge=0.0, le=60.0)
    backoff_max_seconds: float = Field(default=30.0, ge=0.1, le=600.0)

    health_alert_cooldown_minutes: int = Field(default=60, ge=0, le=10080)
    run_on_start: bool = True

    targets: list[TargetConfig]

    @model_validator(mode="after")
    def _consistency(self) -> AppConfig:
        if self.jitter_min_seconds > self.jitter_max_seconds:
            raise ValueError("jitter_min_seconds cannot exceed jitter_max_seconds")
        if self.backoff_base_seconds > self.backoff_max_seconds:
            raise ValueError("backoff_base_seconds cannot exceed backoff_max_seconds")
        names = [target.name for target in self.targets]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ValueError(f"duplicate target names: {', '.join(sorted(duplicates))}")
        return self

    @property
    def enabled_targets(self) -> list[TargetConfig]:
        return [target for target in self.targets if target.enabled]


# ---------------------------------------------------------------------------
# Notification settings (.env)
# ---------------------------------------------------------------------------


class TelegramConfig(StrictModel):
    bot_token: SecretStr = SecretStr("")
    chat_id: str = ""

    @model_validator(mode="after")
    def _complete_credentials(self) -> TelegramConfig:
        has_token = bool(self.bot_token.get_secret_value())
        has_chat = bool(self.chat_id)
        if has_token != has_chat:
            raise ValueError("Telegram requires both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        return self

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token.get_secret_value() and self.chat_id)


class SmtpConfig(StrictModel):
    host: str = ""
    port: int = Field(default=587, ge=1, le=65535)
    username: str = ""
    password: SecretStr = SecretStr("")
    sender: str = ""
    recipients: list[str] = Field(default_factory=list)
    start_tls: bool = True
    use_ssl: bool = False

    @model_validator(mode="after")
    def _transport(self) -> SmtpConfig:
        if self.start_tls and self.use_ssl:
            raise ValueError("SMTP start_tls and use_ssl are mutually exclusive")
        if self.host and not self.recipients:
            raise ValueError("SMTP_HOST is set but SMTP_TO has no recipients")
        if self.host and not (self.sender or self.username):
            raise ValueError("SMTP requires SMTP_FROM or SMTP_USERNAME")
        return self

    @property
    def enabled(self) -> bool:
        return bool(self.host and self.recipients and (self.sender or self.username))


class NotificationSettings(StrictModel):
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    smtp: SmtpConfig = Field(default_factory=SmtpConfig)

    @property
    def enabled_channels(self) -> list[str]:
        channels = []
        if self.telegram.enabled:
            channels.append("telegram")
        if self.smtp.enabled:
            channels.append("email")
        return channels


# ---------------------------------------------------------------------------
# Runtime models
# ---------------------------------------------------------------------------


class AlertReason(StrEnum):
    NEW = "new"
    PRICE_DROP = "price_drop"


class NormalizedItem(StrictModel):
    """A fully normalized, dedupe-ready item."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_name: str
    title: str
    normalized_title: str
    price: float | None = None
    currency: str = "USD"
    url: str
    canonical_url: str
    item_hash: str
    raw: dict[str, str] = Field(default_factory=dict)

    @field_validator("price")
    @classmethod
    def _valid_price(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not math.isfinite(value) or value < 0:
            raise ValueError("price must be finite and non-negative")
        return round(value, 2)

    @classmethod
    def build(
        cls,
        *,
        target_name: str,
        title: str,
        price: float | None,
        url: str,
        currency: str = "USD",
        base_url: str | None = None,
        raw: dict[str, str] | None = None,
    ) -> NormalizedItem:
        canonical = canonicalize_url(url, base=base_url)
        normalized = normalize_title(title)
        return cls(
            target_name=target_name,
            title=re.sub(r"\s+", " ", title).strip(),
            normalized_title=normalized,
            price=price,
            currency=currency,
            url=url,
            canonical_url=canonical,
            item_hash=compute_item_hash(canonical, normalized),
            raw=raw or {},
        )


class HealthAlertKey(StrEnum):
    FETCH_FAILED = "fetch_failed"
    EXTRACTION_FAILED = "extraction_failed"
    DEGRADED = "degraded"


class NotificationResult(BaseModel):
    delivered: bool
    channels: dict[str, bool] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)


class RunStatus(StrEnum):
    SUCCESS = "success"
    DEGRADED = "degraded"
    FAILED = "failed"


class ScrapeResult(BaseModel):
    """Outcome of one target fetch + extraction cycle."""

    target_name: str
    ok: bool
    items: list[NormalizedItem] = Field(default_factory=list)
    extraction_failures: int = 0
    degraded: bool = False
    attempts: int = 0
    http_status: int | None = None
    error: str | None = None
    health_key: HealthAlertKey | None = None
    screenshot: str | None = None
    duration_seconds: float = 0.0

    @property
    def status(self) -> RunStatus:
        if not self.ok:
            return RunStatus.FAILED
        if self.degraded:
            return RunStatus.DEGRADED
        return RunStatus.SUCCESS

    def summary(self) -> dict[str, Any]:
        return {
            "target": self.target_name,
            "status": self.status.value,
            "items": len(self.items),
            "extraction_failures": self.extraction_failures,
            "attempts": self.attempts,
            "http_status": self.http_status,
            "error": self.error,
            "screenshot": self.screenshot,
            "duration_seconds": round(self.duration_seconds, 3),
        }
