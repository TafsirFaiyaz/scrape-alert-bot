"""Transactional alert delivery over Telegram Bot API and SMTP.

Alerts are queued in SQLite before this module is called. Delivery is
at-least-once: if any configured channel fails, the caller keeps the pending
obligation and retries on the next cycle.
"""

from __future__ import annotations

import asyncio
import html
import logging
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import aiosmtplib
import httpx

from models import (
    AlertReason,
    NormalizedItem,
    NotificationResult,
    NotificationSettings,
    TargetConfig,
)
from utils import format_money, price_drop_percent, utc_now

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
TELEGRAM_PHOTO_API = "https://api.telegram.org/bot{token}/sendPhoto"
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_MAX_ATTEMPTS = 3


class Notifier:
    """Fan-out dispatcher with independent channel outcomes."""

    def __init__(
        self,
        settings: NotificationSettings,
        *,
        dry_run: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.dry_run = dry_run
        self._http_client = http_client
        self._owns_client = http_client is None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def send_item_alert(
        self,
        item: NormalizedItem,
        reason: AlertReason,
        previous_price: float | None = None,
    ) -> NotificationResult:
        subject, text, html_body, telegram_body = build_item_message(item, reason, previous_price)

        if self.dry_run:
            logger.info("DRY RUN alert\n%s", text)
            return NotificationResult(delivered=True, channels={"dry_run": True})

        channels = self.settings.enabled_channels
        if not channels:
            return NotificationResult(
                delivered=False,
                errors=[
                    "No notification channels configured. "
                    "Set TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID or SMTP_* in .env."
                ],
            )

        logger.info(
            "Dispatching %s alert for '%s' via %s",
            reason.value,
            item.title,
            ", ".join(channels),
        )
        return await self._dispatch(
            subject=subject,
            text=text,
            html_body=html_body,
            telegram_body=telegram_body,
        )

    async def send_health_alert(
        self,
        target: TargetConfig,
        error: str,
        *,
        screenshot: str | None = None,
    ) -> NotificationResult:
        subject = f"[Scraper health] {target.name} needs attention"
        text = (
            f"Target: {target.name}\n"
            f"URL: {target.url}\n"
            f"Time: {utc_now().isoformat(timespec='seconds')}\n"
            f"Error: {error}\n"
            f"Debug screenshot: {screenshot or 'not captured'}\n\n"
            "The scraper will keep running. Check the selectors or the site."
        )
        html_body = (
            "<h2>Scraper health warning</h2>"
            f"<p><b>Target:</b> {html.escape(target.name)}<br>"
            f"<b>URL:</b> {html.escape(target.url)}<br>"
            f"<b>Time:</b> {html.escape(utc_now().isoformat(timespec='seconds'))}<br>"
            f"<b>Error:</b> <code>{html.escape(error)}</code><br>"
            f"<b>Screenshot:</b> {html.escape(screenshot or 'not captured')}</p>"
            "<p>The scraper will keep running. Check the selectors or the site.</p>"
        )
        telegram_body = (
            "⚠️ <b>Scraper health warning</b>\n"
            f"<b>Target:</b> {html.escape(target.name)}\n"
            f"<b>URL:</b> {html.escape(target.url)}\n"
            f"<b>Error:</b> {html.escape(error)}\n"
            f"<b>Screenshot:</b> {html.escape(screenshot or 'not captured')}"
        )

        if self.dry_run:
            logger.warning("DRY RUN health alert\n%s", text)
            return NotificationResult(delivered=True, channels={"dry_run": True})

        channels = self.settings.enabled_channels
        if not channels:
            return NotificationResult(
                delivered=False,
                errors=["No notification channels configured for health alerts."],
            )

        return await self._dispatch(
            subject=subject,
            text=text,
            html_body=html_body,
            telegram_body=telegram_body,
            screenshot=screenshot,
        )

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    async def _dispatch(
        self,
        *,
        subject: str,
        text: str,
        html_body: str,
        telegram_body: str,
        screenshot: str | None = None,
    ) -> NotificationResult:
        results: dict[str, bool] = {}
        errors: list[str] = []
        client = self._http_client or httpx.AsyncClient(timeout=httpx.Timeout(20.0))
        try:
            tasks: list[tuple[str, Any]] = []
            if self.settings.telegram.enabled:
                tasks.append(
                    (
                        "telegram",
                        self._send_telegram(
                            client,
                            telegram_body=telegram_body,
                            plain_text=text,
                            screenshot=screenshot,
                        ),
                    )
                )
            if self.settings.smtp.enabled:
                tasks.append(
                    (
                        "email",
                        self._send_email(
                            subject=subject,
                            text=text,
                            html_body=html_body,
                            screenshot=screenshot,
                        ),
                    )
                )

            outcomes = await asyncio.gather(
                *(coroutine for _, coroutine in tasks), return_exceptions=True
            )
            for (name, _), outcome in zip(tasks, outcomes, strict=True):
                if isinstance(outcome, Exception):
                    results[name] = False
                    errors.append(f"{name}: {outcome}")
                    logger.error("%s delivery failed: %s", name, outcome)
                else:
                    results[name] = True
                    logger.info("%s delivery succeeded", name)
        finally:
            if self._owns_client:
                await client.aclose()

        return NotificationResult(
            delivered=all(results.values()) and bool(results),
            channels=results,
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Telegram
    # ------------------------------------------------------------------

    async def _send_telegram(
        self,
        client: httpx.AsyncClient,
        *,
        telegram_body: str,
        plain_text: str,
        screenshot: str | None,
    ) -> None:
        telegram = self.settings.telegram
        token = telegram.bot_token.get_secret_value()
        caption = _truncate(_html_to_text(telegram_body), TELEGRAM_CAPTION_LIMIT)
        attachment = await asyncio.to_thread(_load_attachment, screenshot)

        if attachment is not None:
            try:
                filename, payload = attachment
                await self._telegram_request_with_retries(
                    client,
                    TELEGRAM_PHOTO_API.format(token=token),
                    data={
                        "chat_id": telegram.chat_id,
                        "caption": caption,
                    },
                    files={"photo": (filename, payload, "image/png")},
                )
                return
            except Exception as exc:
                # A photo failure should never suppress the underlying alert.
                logger.warning("Telegram photo delivery failed (%s); sending text", exc)

        payload: dict[str, Any] = {
            "chat_id": telegram.chat_id,
            "disable_web_page_preview": True,
        }
        if len(telegram_body) <= 4000:
            payload["text"] = telegram_body
            payload["parse_mode"] = "HTML"
        else:
            # Avoid cutting an HTML tag in half; the plain-text variant is
            # already lossless and bounded.
            payload["text"] = _truncate(plain_text, 4096)

        await self._telegram_request_with_retries(
            client,
            TELEGRAM_API.format(token=token),
            json=payload,
        )

    async def _telegram_request_with_retries(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> None:
        last_error: str | None = None
        for attempt in range(TELEGRAM_MAX_ATTEMPTS):
            try:
                response = await client.post(url, json=json, data=data, files=files)
            except httpx.HTTPError as exc:
                last_error = f"network error: {exc}"
            else:
                if response.status_code == 200:
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = {}
                    if payload.get("ok", True):
                        return
                    last_error = f"Telegram API error: {payload.get('description', 'unknown')}"
                elif response.status_code == 429:
                    retry_after = _telegram_retry_after(response)
                    last_error = "Telegram rate limit (429)"
                    if attempt < TELEGRAM_MAX_ATTEMPTS - 1:
                        await asyncio.sleep(retry_after)
                        continue
                elif response.status_code >= 500:
                    last_error = f"Telegram server error ({response.status_code})"
                else:
                    detail = _safe_telegram_error(response)
                    raise RuntimeError(f"Telegram rejected message: {detail}")

            if attempt < TELEGRAM_MAX_ATTEMPTS - 1:
                await asyncio.sleep(2**attempt)
        raise RuntimeError(last_error or "Telegram delivery failed")

    # ------------------------------------------------------------------
    # SMTP
    # ------------------------------------------------------------------

    async def _send_email(
        self,
        *,
        subject: str,
        text: str,
        html_body: str,
        screenshot: str | None,
    ) -> None:
        smtp = self.settings.smtp
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = smtp.sender
        message["To"] = ", ".join(smtp.recipients)
        message.set_content(text)
        message.add_alternative(html_body, subtype="html")
        attachment = await asyncio.to_thread(_load_attachment, screenshot)

        if attachment is not None:
            filename, data = attachment
            message.add_attachment(
                data,
                maintype="image",
                subtype="png",
                filename=filename,
            )

        await aiosmtplib.send(
            message,
            hostname=smtp.host,
            port=smtp.port,
            username=smtp.username or None,
            password=smtp.password.get_secret_value() or None,
            start_tls=smtp.start_tls,
            use_tls=smtp.use_ssl,
            timeout=25,
        )


# ----------------------------------------------------------------------
# Message formatting (pure functions, unit-tested)
# ----------------------------------------------------------------------


def build_item_message(
    item: NormalizedItem,
    reason: AlertReason,
    previous_price: float | None,
) -> tuple[str, str, str, str]:
    label = "Price drop" if reason is AlertReason.PRICE_DROP else "New item"

    current = format_money(item.price, item.currency)
    previous = format_money(previous_price, item.currency)
    drop = price_drop_percent(previous_price, item.price)
    drop_suffix = f" (-{drop:g}%)" if drop is not None else ""
    price_line = (
        f"{previous} → {current}{drop_suffix}"
        if reason is AlertReason.PRICE_DROP and previous_price is not None
        else current
    )

    subject = f"[Scrape alert] {label}: {item.title}"
    text = (
        f"{label} — {item.target_name}\n"
        f"{item.title}\n"
        f"Price: {price_line}\n"
        f"URL: {item.canonical_url}\n"
        f"Detected: {utc_now().isoformat(timespec='seconds')}"
    )

    title = html.escape(item.title)
    safe_url = html.escape(item.canonical_url, quote=True)
    html_body = (
        f"<h2>{html.escape(label)} — {html.escape(item.target_name)}</h2>"
        f"<p><b>{title}</b></p>"
        f"<p><b>Price:</b> {html.escape(price_line)}</p>"
        f"<p><a href='{safe_url}'>{html.escape(item.canonical_url)}</a></p>"
        f"<p><small>Detected {html.escape(utc_now().isoformat(timespec='seconds'))}</small></p>"
    )
    telegram_body = (
        f"🚨 <b>{html.escape(label)}</b> — {html.escape(item.target_name)}\n"
        f"<b>{title}</b>\n"
        f"<b>Price:</b> {html.escape(price_line)}\n"
        f"<a href='{safe_url}'>Open listing</a>\n"
        f"<small>{html.escape(utc_now().isoformat(timespec='seconds'))}</small>"
    )
    return subject, text, html_body, telegram_body


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _html_to_text(value: str) -> str:
    """Flatten Telegram HTML into a plain caption (safe for sendPhoto)."""
    parser = _TextExtractor()
    parser.feed(value)
    return " ".join("".join(parser.parts).split())


def _load_attachment(path: str | None) -> tuple[str, bytes] | None:
    """Read a screenshot off the event loop; return (filename, bytes)."""
    if not path:
        return None
    file = Path(path)
    try:
        if not file.is_file():
            return None
        return file.name, file.read_bytes()
    except OSError:
        logger.warning("Could not read attachment %s", path, exc_info=True)
        return None


def _telegram_retry_after(response: httpx.Response) -> float:
    try:
        payload = response.json()
        return float(payload.get("parameters", {}).get("retry_after", 5))
    except (ValueError, TypeError):
        return 5.0


def _safe_telegram_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
        return str(payload.get("description", f"HTTP {response.status_code}"))
    except ValueError:
        return f"HTTP {response.status_code}"
