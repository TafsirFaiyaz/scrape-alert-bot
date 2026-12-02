from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from main import ScrapeBot
from models import (
    AlertReason,
    HealthAlertKey,
    NormalizedItem,
    NotificationResult,
    RunStatus,
    ScrapeResult,
)
from storage import Storage
from tests.support import make_app_config, make_item, make_target


@dataclass
class FakeNotifier:
    delivered: bool = True
    item_calls: list[dict[str, Any]] = field(default_factory=list)
    health_calls: list[dict[str, Any]] = field(default_factory=list)

    async def send_item_alert(
        self,
        item: NormalizedItem,
        reason: AlertReason,
        previous_price: float | None = None,
    ) -> NotificationResult:
        self.item_calls.append({"item": item, "reason": reason, "previous_price": previous_price})
        return NotificationResult(
            delivered=self.delivered,
            channels={"fake": self.delivered},
            errors=[] if self.delivered else ["fake failure"],
        )

    async def send_health_alert(
        self,
        target: Any,
        error: str,
        *,
        screenshot: str | None = None,
    ) -> NotificationResult:
        self.health_calls.append({"target": target.name, "error": error, "screenshot": screenshot})
        return NotificationResult(delivered=self.delivered, channels={"fake": self.delivered})


def make_bot(tmp_path, target, notifier, **config_overrides):
    config = make_app_config(tmp_path, [target], **config_overrides)
    storage = Storage(":memory:")
    bot = ScrapeBot(config, storage, notifier, dry_run=True)
    return bot, storage


def result_for(target, items, **overrides) -> ScrapeResult:
    data = {"target_name": target.name, "ok": True, "items": items}
    data.update(overrides)
    return ScrapeResult.model_validate(data)


async def test_new_item_alert_then_deduplicated(tmp_path) -> None:
    target = make_target("https://shop.test/catalogue")
    notifier = FakeNotifier()
    bot, storage = make_bot(tmp_path, target, notifier)
    try:
        item = make_item(price=100, url="https://shop.test/p/1")
        first = await bot.process_scrape_result(target, result_for(target, [item]))
        assert first.alerts_sent == 1
        assert first.items_new == 1
        assert notifier.item_calls[0]["reason"] is AlertReason.NEW

        second = await bot.process_scrape_result(target, result_for(target, [item]))
        assert second.alerts_sent == 0
        assert len(notifier.item_calls) == 1
        row = storage.get_item(item.item_hash)
        assert row is not None
        assert row["alert_sent"] == 1
    finally:
        storage.close()


async def test_price_drop_alert_uses_previous_price(tmp_path) -> None:
    target = make_target("https://shop.test/catalogue")
    notifier = FakeNotifier()
    bot, storage = make_bot(tmp_path, target, notifier)
    try:
        original = make_item(price=100, url="https://shop.test/p/1")
        await bot.process_scrape_result(target, result_for(target, [original]))

        dropped = make_item(price=79.5, url="https://shop.test/p/1")
        processed = await bot.process_scrape_result(target, result_for(target, [dropped]))
        assert processed.alerts_sent == 1
        assert notifier.item_calls[-1]["reason"] is AlertReason.PRICE_DROP
        assert notifier.item_calls[-1]["previous_price"] == 100.0
    finally:
        storage.close()


async def test_canonical_url_and_title_case_are_deduplicated(tmp_path) -> None:
    target = make_target("https://shop.test/catalogue")
    notifier = FakeNotifier()
    bot, storage = make_bot(tmp_path, target, notifier)
    try:
        first = make_item(title="Great Deal", price=50, url="https://shop.test/p/1?utm_source=a")
        second = make_item(title="  great   deal ", price=50, url="https://shop.test/p/1#reviews")
        assert first.item_hash == second.item_hash

        await bot.process_scrape_result(target, result_for(target, [first]))
        processed = await bot.process_scrape_result(target, result_for(target, [second]))
        assert processed.alerts_sent == 0
        assert len(notifier.item_calls) == 1
    finally:
        storage.close()


async def test_price_threshold_suppresses_and_later_allows_alert(tmp_path) -> None:
    target = make_target(
        "https://shop.test/catalogue",
        filters={"min_price": None, "max_price": 50},
    )
    notifier = FakeNotifier()
    bot, storage = make_bot(tmp_path, target, notifier)
    try:
        expensive = make_item(price=100, url="https://shop.test/p/1")
        processed = await bot.process_scrape_result(target, result_for(target, [expensive]))
        assert processed.alerts_sent == 0
        assert processed.suppressed == 1
        assert notifier.item_calls == []
        row = storage.get_item(expensive.item_hash)
        assert row is not None
        assert row["alert_sent"] == 0
        assert row["pending_alert"] is None

        cheap = make_item(price=40, url="https://shop.test/p/1")
        processed = await bot.process_scrape_result(target, result_for(target, [cheap]))
        assert processed.alerts_sent == 1
        assert notifier.item_calls[-1]["reason"] is AlertReason.NEW
    finally:
        storage.close()


async def test_failed_delivery_keeps_pending_alert(tmp_path) -> None:
    target = make_target("https://shop.test/catalogue")
    notifier = FakeNotifier(delivered=False)
    bot, storage = make_bot(tmp_path, target, notifier)
    try:
        item = make_item(price=100, url="https://shop.test/p/1")
        processed = await bot.process_scrape_result(target, result_for(target, [item]))
        assert processed.alerts_sent == 0
        assert processed.alert_failures == 1
        assert processed.status is RunStatus.DEGRADED
        assert processed.error == "1 alert(s) could not be delivered"
        row = storage.get_item(item.item_hash)
        assert row is not None
        assert row["alert_sent"] == 0
        assert row["pending_alert"] == "new"
        assert row["alert_attempts"] == 1
    finally:
        storage.close()


async def test_health_warning_is_sent_and_throttled(tmp_path) -> None:
    target = make_target("https://shop.test/catalogue")
    notifier = FakeNotifier()
    bot, storage = make_bot(tmp_path, target, notifier)
    try:
        failure = result_for(
            target,
            [],
            ok=False,
            health_key=HealthAlertKey.EXTRACTION_FAILED,
            error="no items",
            screenshot="/tmp/debug.png",
        )
        first = await bot.process_scrape_result(target, failure)
        assert first.health_alert_sent
        assert len(notifier.health_calls) == 1
        assert notifier.health_calls[0]["screenshot"] == "/tmp/debug.png"

        second = await bot.process_scrape_result(target, failure)
        assert not second.health_alert_sent
        assert len(notifier.health_calls) == 1
        assert second.status is RunStatus.FAILED
    finally:
        storage.close()


async def test_degraded_result_is_marked_and_warned(tmp_path) -> None:
    target = make_target("https://shop.test/catalogue")
    notifier = FakeNotifier()
    bot, storage = make_bot(tmp_path, target, notifier)
    try:
        scrape = result_for(
            target,
            [make_item(price=10, url="https://shop.test/p/1")],
            degraded=True,
            extraction_failures=2,
            health_key=HealthAlertKey.DEGRADED,
        )
        processed = await bot.process_scrape_result(target, scrape)
        assert processed.status is RunStatus.DEGRADED
        assert processed.health_alert_sent
        assert "Partial extraction" in notifier.health_calls[0]["error"]
    finally:
        storage.close()
