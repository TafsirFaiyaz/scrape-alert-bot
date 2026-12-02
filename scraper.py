"""Anti-fragile async Playwright scraper.

Design notes
------------
* One fresh browser context per target/attempt, always closed in ``finally``.
* Requests are serialized through a lock and spaced by a random 2-6s gap.
* HTTP 408/425/429/5xx and transient browser errors use exponential backoff.
* Extraction tries primary then fallback selectors per field.
* Any unrecoverable fetch/extraction failure produces a full-page screenshot.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin

from playwright.async_api import (
    Browser,
    BrowserContext,
    ElementHandle,
    Page,
    Playwright,
    Response,
    async_playwright,
)
from playwright.async_api import (
    Error as PlaywrightError,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)

from models import (
    AppConfig,
    FieldSelector,
    HealthAlertKey,
    NormalizedItem,
    ScrapeResult,
    TargetConfig,
)
from utils import parse_price, slugify

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = {408, 425, 429}
MAX_RETRY_AFTER_SECONDS = 120
EXTRACTION_FAILURE_RATIO = 0.5


class ScraperError(RuntimeError):
    """Base class for scraper failures."""


class FetchError(ScraperError):
    """Navigation or HTTP-level failure."""


class ExtractionError(ScraperError):
    """The page loaded but no usable items could be extracted."""


class Scraper:
    """Owns the Playwright browser lifecycle and per-target scrape pipeline."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._request_lock = asyncio.Lock()
        self._last_request_at: float | None = None
        self._screenshot_dir = Path(config.error_screenshot_dir).expanduser().resolve()
        self._screenshot_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._browser is not None:
            return
        self._playwright = await async_playwright().start()
        browser_type = getattr(self._playwright, self.config.browser)
        logger.info("Launching %s (headless=%s)", self.config.browser, self.config.headless)
        self._browser = await browser_type.launch(headless=self.config.headless)

    async def stop(self) -> None:
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None

    async def __aenter__(self) -> Scraper:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.stop()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run_target(self, target: TargetConfig) -> ScrapeResult:
        started = time.monotonic()
        last_error: Exception | None = None
        last_status: int | None = None
        attempts = 0

        if self._browser is None:
            raise ScraperError("Scraper.start() must be called before run_target()")

        for attempt in range(self.config.max_retries + 1):
            attempts = attempt + 1
            is_final = attempt >= self.config.max_retries
            context: BrowserContext | None = None
            page: Page | None = None

            try:
                context = await self._new_context()
                page = await context.new_page()
                page.set_default_timeout(self.config.action_timeout_ms)

                logger.info(
                    "Fetching %s (attempt %d/%d)",
                    target.url,
                    attempts,
                    self.config.max_retries + 1,
                )
                response = await self._navigate(page, target.url)
                last_status = response.status if response is not None else None

                if last_status is not None and _is_retryable(last_status):
                    last_error = FetchError(f"HTTP {last_status}")
                    if not is_final:
                        await self._backoff(attempt, response)
                        continue
                    screenshot = await self._capture_failure(page, target, f"http-{last_status}")
                    return self._failure(
                        target,
                        error=str(last_error),
                        health_key=HealthAlertKey.FETCH_FAILED,
                        screenshot=screenshot,
                        attempts=attempts,
                        status=last_status,
                        started=started,
                    )

                if last_status is not None and last_status >= 400:
                    # 401/403/404 are not transient; retrying usually makes
                    # throttling or blocking worse.
                    screenshot = await self._capture_failure(page, target, f"http-{last_status}")
                    return self._failure(
                        target,
                        error=f"HTTP {last_status} from {target.url}",
                        health_key=HealthAlertKey.FETCH_FAILED,
                        screenshot=screenshot,
                        attempts=attempts,
                        status=last_status,
                        started=started,
                    )

                if target.wait_for is not None:
                    try:
                        await page.wait_for_selector(
                            target.wait_for.playwright_selector,
                            timeout=self.config.action_timeout_ms,
                        )
                    except PlaywrightTimeoutError as exc:
                        raise ExtractionError(
                            "wait_for selector did not appear: "
                            f"{target.wait_for.playwright_selector}"
                        ) from exc

                items, failures = await self.extract_items(page, target)
                if not items:
                    raise ExtractionError(
                        "no items matched the selector chain "
                        f"({len(failures)} candidate(s) rejected)"
                    )

                total = len(items) + len(failures)
                ratio = len(failures) / total if total else 0.0
                degraded = ratio >= EXTRACTION_FAILURE_RATIO
                if degraded:
                    logger.warning(
                        "%s: %d/%d candidate items failed validation (%.0f%%)",
                        target.name,
                        len(failures),
                        total,
                        ratio * 100,
                    )
                else:
                    logger.info("%s: extracted %d item(s)", target.name, len(items))

                screenshot = None
                health_key = None
                if degraded:
                    screenshot = await self._capture_failure(page, target, "partial-extraction")
                    health_key = HealthAlertKey.DEGRADED

                return ScrapeResult(
                    target_name=target.name,
                    ok=True,
                    items=items,
                    extraction_failures=len(failures),
                    degraded=degraded,
                    attempts=attempts,
                    http_status=last_status,
                    health_key=health_key,
                    screenshot=screenshot,
                    duration_seconds=time.monotonic() - started,
                )

            except asyncio.CancelledError:
                raise
            except (PlaywrightTimeoutError, PlaywrightError, ExtractionError) as exc:
                last_error = exc
                if not is_final and _is_transient(exc):
                    logger.warning(
                        "%s attempt %d failed (%s); retrying",
                        target.name,
                        attempts,
                        exc,
                    )
                    await self._backoff(attempt)
                    continue

                screenshot = None
                if page is not None and not page.is_closed():
                    kind = "extraction" if isinstance(exc, ExtractionError) else "browser"
                    screenshot = await self._capture_failure(page, target, kind)
                key = (
                    HealthAlertKey.EXTRACTION_FAILED
                    if isinstance(exc, ExtractionError)
                    else HealthAlertKey.FETCH_FAILED
                )
                return self._failure(
                    target,
                    error=f"{type(exc).__name__}: {exc}",
                    health_key=key,
                    screenshot=screenshot,
                    attempts=attempts,
                    status=last_status,
                    started=started,
                )
            except Exception as exc:  # pragma: no cover - defensive boundary
                logger.exception("%s: unexpected scrape failure", target.name)
                screenshot = None
                if page is not None and not page.is_closed():
                    screenshot = await self._capture_failure(page, target, "unexpected")
                return self._failure(
                    target,
                    error=f"{type(exc).__name__}: {exc}",
                    health_key=HealthAlertKey.FETCH_FAILED,
                    screenshot=screenshot,
                    attempts=attempts,
                    status=last_status,
                    started=started,
                )
            finally:
                if page is not None:
                    try:
                        await page.close()
                    except PlaywrightError:
                        logger.debug("page close failed", exc_info=True)
                if context is not None:
                    try:
                        await context.close()
                    except PlaywrightError:
                        logger.debug("context close failed", exc_info=True)

        return self._failure(
            target,
            error=str(last_error or "unknown scrape failure"),
            health_key=HealthAlertKey.FETCH_FAILED,
            screenshot=None,
            attempts=attempts,
            status=last_status,
            started=started,
        )

    # ------------------------------------------------------------------
    # Extraction
    # ------------------------------------------------------------------

    async def extract_items(
        self, page: Page, target: TargetConfig
    ) -> tuple[list[NormalizedItem], list[str]]:
        """Extract and normalize items, returning ``(valid, failure_reasons)``."""
        handles = await self._query_items(page, target)
        items: list[NormalizedItem] = []
        failures: list[str] = []
        seen_hashes: set[str] = set()

        for index, handle in enumerate(handles[: target.max_items]):
            try:
                title = await self._extract_field(handle, target.fields.title)
                if not title:
                    failures.append(f"item[{index}]: title missing")
                    continue

                price_text = None
                if target.fields.price is not None:
                    price_text = await self._extract_field(handle, target.fields.price)
                price = parse_price(price_text)

                if target.fields.price is not None and price is None:
                    failures.append(f"item[{index}]: price missing/unparseable ({price_text!r})")
                    continue

                href = None
                if target.fields.url is not None:
                    href = await self._extract_field(handle, target.fields.url)
                absolute_url = urljoin(page.url, href) if href else page.url

                item = NormalizedItem.build(
                    target_name=target.name,
                    title=title,
                    price=price,
                    url=absolute_url,
                    currency=target.alert.currency,
                    base_url=page.url,
                    raw={"title": title, "price": price_text or "", "url": href or ""},
                )
                if item.item_hash in seen_hashes:
                    logger.debug("%s: duplicate item in page ignored: %s", target.name, title)
                    continue
                seen_hashes.add(item.item_hash)
                items.append(item)
            except Exception as exc:  # malformed individual item must not kill the run
                failures.append(f"item[{index}]: {type(exc).__name__}: {exc}")

        return items, failures

    async def _query_items(self, page: Page, target: TargetConfig) -> list[ElementHandle]:
        for spec in target.item_selector_chain:
            handles = await page.query_selector_all(spec.playwright_selector)
            if handles:
                logger.debug(
                    "%s: item selector matched %d node(s): %s",
                    target.name,
                    len(handles),
                    spec.playwright_selector,
                )
                return handles
        return []

    async def _extract_field(self, handle: ElementHandle, field: FieldSelector) -> str | None:
        for spec in field.chain:
            try:
                element = await handle.query_selector(spec.playwright_selector)
                if element is None:
                    continue
                if spec.attribute:
                    value = await element.get_attribute(spec.attribute)
                else:
                    value = await element.inner_text()
            except PlaywrightError:
                logger.debug("selector failed: %s", spec.playwright_selector, exc_info=True)
                continue

            if value is None:
                continue
            value = re.sub(r"\s+", " ", value).strip()
            if not value:
                continue

            if spec.regex:
                match = re.search(spec.regex, value, flags=re.DOTALL)
                if not match:
                    continue
                value = match.group(1) if match.groups() else match.group(0)
                value = value.strip()
                if not value:
                    continue
            return value
        return None

    # ------------------------------------------------------------------
    # Browser / politeness / retries
    # ------------------------------------------------------------------

    async def _new_context(self) -> BrowserContext:
        assert self._browser is not None
        return await self._browser.new_context(
            user_agent=self.config.user_agent,
            viewport={
                "width": self.config.viewport_width,
                "height": self.config.viewport_height,
            },
            locale="en-US",
            timezone_id="UTC",
            extra_http_headers={
                "Accept-Language": "en-US,en;q=0.9",
                "DNT": "1",
            },
        )

    async def _navigate(self, page: Page, url: str) -> Response | None:
        """Serialize requests and enforce the randomized inter-request gap."""
        async with self._request_lock:
            await self._wait_for_gap()
            started = time.monotonic()
            try:
                response = await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=self.config.navigation_timeout_ms,
                )
            finally:
                self._last_request_at = started
            return response

    async def _wait_for_gap(self) -> None:
        if self._last_request_at is None:
            return
        gap = random.uniform(self.config.jitter_min_seconds, self.config.jitter_max_seconds)
        elapsed = time.monotonic() - self._last_request_at
        remaining = gap - elapsed
        if remaining > 0:
            logger.debug("Politeness delay: %.2fs", remaining)
            await asyncio.sleep(remaining)

    async def _backoff(self, attempt: int, response: Response | None = None) -> None:
        retry_after = _retry_after_seconds(response)
        if retry_after is not None:
            delay = min(retry_after, MAX_RETRY_AFTER_SECONDS)
            logger.info("Server asked to retry after %.1fs", delay)
        else:
            base = self.config.backoff_base_seconds * (2**attempt)
            delay = min(
                base + random.uniform(0, self.config.backoff_base_seconds),
                self.config.backoff_max_seconds,
            )
        logger.info("Backing off for %.2fs", delay)
        if delay > 0:
            await asyncio.sleep(delay)

    async def _capture_failure(self, page: Page, target: TargetConfig, reason: str) -> str | None:
        timestamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
        filename = f"{timestamp}_{slugify(target.name)}_{slugify(reason)}.png"
        path = self._screenshot_dir / filename
        try:
            await page.screenshot(path=str(path), full_page=True, timeout=15000)
            logger.error("Captured failure screenshot: %s", path)
            return str(path)
        except Exception:
            logger.exception("Failed to capture screenshot for %s", target.name)
            return None

    @staticmethod
    def _failure(
        target: TargetConfig,
        *,
        error: str,
        health_key: HealthAlertKey,
        screenshot: str | None,
        attempts: int,
        status: int | None,
        started: float,
    ) -> ScrapeResult:
        logger.error("%s failed after %d attempt(s): %s", target.name, attempts, error)
        return ScrapeResult(
            target_name=target.name,
            ok=False,
            attempts=attempts,
            http_status=status,
            error=error,
            health_key=health_key,
            screenshot=screenshot,
            duration_seconds=time.monotonic() - started,
        )


def _is_retryable(status: int) -> bool:
    return status in RETRYABLE_STATUS or status >= 500


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, ExtractionError):
        return True
    if isinstance(exc, PlaywrightTimeoutError):
        return True
    message = str(exc).lower()
    transient_markers = (
        "timeout",
        "net::err",
        "connection",
        "temporarily unavailable",
        "target closed",
        "browser has disconnected",
    )
    return any(marker in message for marker in transient_markers)


def _retry_after_seconds(response: Response | None) -> float | None:
    if response is None:
        return None
    headers = {key.lower(): value for key, value in response.headers.items()}
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None
