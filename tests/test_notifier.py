from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

import notifier as notifier_module
from models import AlertReason, NotificationSettings
from notifier import Notifier, _html_to_text, build_item_message
from tests.support import make_item, make_target


def telegram_settings() -> NotificationSettings:
    return NotificationSettings.model_validate(
        {
            "telegram": {"bot_token": "123:secret", "chat_id": "42"},
            "smtp": {},
        }
    )


async def test_dry_run_delivers_without_channels() -> None:
    notifier = Notifier(NotificationSettings(), dry_run=True)
    result = await notifier.send_item_alert(
        make_item(price=10), AlertReason.NEW, previous_price=None
    )
    assert result.delivered
    assert result.channels == {"dry_run": True}


async def test_no_channels_is_a_delivery_failure() -> None:
    notifier = Notifier(NotificationSettings())
    result = await notifier.send_item_alert(make_item(price=10), AlertReason.NEW)
    assert not result.delivered
    assert "No notification channels" in result.errors[0]


async def test_telegram_payload_and_html_escaping() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        notifier = Notifier(telegram_settings(), http_client=client)
        item = make_item(title="<script>alert(1)</script> Deal", price=80, currency="USD")
        result = await notifier.send_item_alert(item, AlertReason.PRICE_DROP, 100)

    assert result.delivered
    assert result.channels == {"telegram": True}
    assert captured["url"].endswith("/bot123:secret/sendMessage")
    payload = captured["payload"]
    assert payload["chat_id"] == "42"
    assert payload["parse_mode"] == "HTML"
    assert "&lt;script&gt;" in payload["text"]
    assert "<script>" not in payload["text"]
    assert "$100.00" in payload["text"]
    assert "$80.00" in payload["text"]
    assert "-20%" in payload["text"]


async def test_telegram_rejection_is_reported() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False, "description": "chat not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = Notifier(telegram_settings(), http_client=client)
        result = await notifier.send_item_alert(make_item(price=10), AlertReason.NEW)

    assert not result.delivered
    assert result.channels == {"telegram": False}
    assert "chat not found" in result.errors[0]


async def test_all_channels_must_succeed(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = NotificationSettings.model_validate(
        {
            "telegram": {"bot_token": "123:secret", "chat_id": "42"},
            "smtp": {
                "host": "smtp.test",
                "port": 587,
                "username": "bot@test",
                "password": "pw",
                "sender": "bot@test",
                "recipients": ["ops@test"],
                "start_tls": True,
                "use_ssl": False,
            },
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    async def failing_send(*args: object, **kwargs: object) -> None:
        raise RuntimeError("smtp unavailable")

    monkeypatch.setattr(notifier_module.aiosmtplib, "send", failing_send)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = Notifier(settings, http_client=client)
        result = await notifier.send_item_alert(make_item(price=10), AlertReason.NEW)

    assert not result.delivered
    assert result.channels == {"telegram": True, "email": False}
    assert any("smtp unavailable" in error for error in result.errors)


async def test_email_message_structure(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = NotificationSettings.model_validate(
        {
            "smtp": {
                "host": "smtp.test",
                "port": 587,
                "username": "bot@test",
                "password": "pw",
                "sender": "bot@test",
                "recipients": ["ops@test", "oncall@test"],
                "start_tls": True,
                "use_ssl": False,
            }
        }
    )
    captured: dict[str, Any] = {}

    async def fake_send(message: Any, **kwargs: Any) -> None:
        captured["message"] = message
        captured["kwargs"] = kwargs

    monkeypatch.setattr(notifier_module.aiosmtplib, "send", fake_send)
    notifier = Notifier(settings)
    result = await notifier.send_item_alert(
        make_item(price=80, title="Email Deal"), AlertReason.PRICE_DROP, 100
    )

    assert result.delivered
    message = captured["message"]
    assert message["To"] == "ops@test, oncall@test"
    assert "Price drop" in message["Subject"]
    assert captured["kwargs"]["hostname"] == "smtp.test"
    assert captured["kwargs"]["start_tls"] is True
    assert captured["kwargs"]["use_tls"] is False


async def test_health_alert_dry_run() -> None:
    notifier = Notifier(NotificationSettings(), dry_run=True)
    target = make_target("https://shop.test")
    result = await notifier.send_health_alert(target, "selector missing", screenshot=None)
    assert result.delivered


def test_build_item_message_new_item() -> None:
    subject, text, html_body, telegram_body = build_item_message(
        make_item(price=10), AlertReason.NEW, None
    )
    assert "New item" in subject
    assert "Price: $10.00" in text
    assert "Price:" in html_body
    assert "New item" in telegram_body
    assert "$10.00" in telegram_body


def test_html_to_text_flattens_telegram_caption() -> None:
    assert _html_to_text("<b>Deal</b> — <a href='https://x.test'>Open</a>") == ("Deal — Open")
    assert _html_to_text("&lt;script&gt;") == "<script>"
